#!/usr/bin/env python3
"""Zero-dependency Vimium-style terminal link hint overlay & searchable link picker.

Client-side Python overlay for kitty-mux (and standalone ANSI+OSC 8 terminal dumps):
  - Cell-aligned Vimium hint overlay over a dimmed pane backdrop
  - Full OSC 8 hyperlink support (including soft-wrapped and multi-run spans)
  - Plain HTTP(S)/file URLs, Markdown links, and generic file:line code pointers
  - Soft-wrap and TUI indented/boxed-column URL & path stitching
  - Bottom-up home-row prefix-free Vimium hints (`sadfjklecmpghruiotnvbzqx`)
  - Shared hints across Vimium overlay and searchable `Tab` / `/` list modal
  - Modes: `<hint>` open, `Shift+<hint>` new tab/window, `y`/`Y` copy, `w` force browser,
    `Tab`/`/` searchable list modal with Emacs search bar and clickable OSC 8 rows
  - Auto Catppuccin Mocha (dark) / Latte (light) theme sync via `kitty_mux.theme`
"""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
from dataclasses import dataclass, field
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import unicodedata
from typing import Any
from urllib.parse import unquote, urlsplit

try:
    from . import theme as mux_theme
    from . import tui_term
except ImportError:
    _pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    from kitty_mux import theme as mux_theme
    from kitty_mux import tui_term


# --- Constants ---

# Home-row-first 24-letter hint alphabet (excludes `y` and `w` so copy/web remain 1-key prefixes).
HINT_ALPHABET = 'sadfjklecmpghruiotnvbzqx'
_HINT_ALPHABET_SET = frozenset(HINT_ALPHABET)

MIN_INLINE_MODAL_WIDTH = 56
MIN_INLINE_MODAL_HEIGHT = 12

ACTION_OPEN = 'open'
ACTION_COPY_URL = 'copy_url'
ACTION_COPY_RESOLVED = 'copy_resolved'
ACTION_OPEN_BROWSER = 'open_browser'

MODE_HINTS = 'hints'
MODE_LIST = 'list'

_BOX_BORDER_CHARS = frozenset('│┃┆┊║')
_TRIM_BORDER_CHARS = ' \t│┃┆┊║'
_GAP_PUNCT_CHARS = frozenset('()[]<>:-·—–,')

_KNOWN_CODE_EXTENSIONS = frozenset({
    'rs', 'go', 'cc', 'cpp', 'cxx', 'c', 'h', 'hpp', 'hh',
    'py', 'pyi', 'java', 'kt', 'kts', 'scala', 'swift', 'zig',
    'ts', 'tsx', 'js', 'jsx', 'mjs', 'cjs', 'vue', 'svelte',
    'rb', 'php', 'pl', 'pm', 'ex', 'exs', 'erl', 'hs', 'ml', 'mli',
    'md', 'mdx', 'rst', 'adoc', 'txt', 'org', 'tex',
    'sh', 'bash', 'zsh', 'fish', 'ps1',
    'toml', 'json', 'jsonc', 'yaml', 'yml', 'ini', 'cfg', 'conf', 'env',
    'xml', 'html', 'htm', 'css', 'scss', 'sass', 'less',
    'sql', 'proto', 'graphql', 'gql', 'prisma', 'tf', 'tfvars', 'hcl', 'nix',
    'vim', 'lua', 'el', 'scm', 'cmake', 'mk', 'bzl', 'bazel',
    'diff', 'patch', 'log', 'csv', 'tsv', 'lock',
    'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico', 'pdf',
})

_KNOWN_CODE_BASENAMES = frozenset({
    'Makefile', 'GNUmakefile', 'Dockerfile', 'Containerfile', 'Justfile',
    'Rakefile', 'Gemfile', 'Procfile', 'Vagrantfile', 'Brewfile',
    'BUILD', 'BUILD.bazel', 'WORKSPACE', 'WORKSPACE.bazel', 'CMakeLists.txt',
    '.tmux.conf', '.vimrc', '.zshrc', '.bashrc', '.zshenv', '.zprofile',
    '.profile', '.gitignore', '.gitconfig', '.editorconfig', '.env',
})

_IMAGE_EXTENSIONS = frozenset({
    'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico',
})

_DOC_EXTENSIONS = frozenset({
    'md', 'mdx', 'rst', 'adoc', 'txt', 'org',
})

_COMMON_DOMAIN_TLDS = frozenset({
    'com', 'org', 'net', 'io', 'dev', 'ai', 'co', 'edu', 'gov', 'app',
    'xyz', 'me', 'gg', 'tv', 'sh', 'uk', 'de', 'fr', 'jp', 'cn', 'ca', 'au',
})

_URL_SCHEME_RE = re.compile(r'^(?:https?|file)://', re.IGNORECASE)
_ANY_SCHEME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.-]*://')
_PLAIN_URL_RE = re.compile(r'(?i:https?|file)://[^\s<>"\'\]]+')
_MD_LINK_RE = re.compile(
    r'\[([^\[\]\n]+)\]\(\s*((?i:https?|file)://[^\s\n]+?)\s*\)'
)
_FILE_PATH_RE = re.compile(
    r'(?:^|(?<=[\s(\[<`"\',;]))'
    r'((?:(?:~|\.\.?)(?:/[a-zA-Z0-9_.+-]+)+|/[a-zA-Z0-9_.+-]+(?:/[a-zA-Z0-9_.+-]+)*|[a-zA-Z0-9_.+-]+(?:/[a-zA-Z0-9_.+-]+)+)'
    r'(?::\d+(?::\d+)?(?:-\d+(?::\d+)?)?)?)'
)
_LINE_SUFFIX_RE = re.compile(r'^(.*?):(\d+)(?::\d+)?(?:-(\d+)(?::\d+)?)?$')
_PR_PATH_RE = re.compile(r'/(?:pull|pulls|merge_requests)/\d+(?:/|$|\?|#)|/commit/[0-9a-fA-F]{7,40}(?:/|$|\?|#)')
_ISSUE_PATH_RE = re.compile(r'/issues/\d+(?:/|$|\?|#)')

_LIST_HINTS: tuple[tuple[str, str], ...] = (
    ('a-z/Enter', 'open'),
    ('Shift', 'win'),
    ('y/Y', 'copy'),
    ('w', 'web'),
    ('/', 'find'),
    ('Esc', 'close'),
)

_LIST_HINTS_WITH_TAB: tuple[tuple[str, str], ...] = (
    ('a-z/Enter', 'open'),
    ('Shift', 'win'),
    ('y/Y', 'copy'),
    ('w', 'web'),
    ('/', 'find'),
    ('Tab', 'hints'),
    ('Esc', 'close'),
)


# --- Data Models ---

@dataclass
class VisualLinkSegment:
    """Half-open display column span `[col_start, col_end)` on 0-based `row`."""
    row: int
    col_start: int
    col_end: int

    def to_dict(self) -> dict[str, int]:
        return {'row': self.row, 'col_start': self.col_start, 'col_end': self.col_end}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> 'VisualLinkSegment':
        return cls(row=int(d['row']), col_start=int(d['col_start']), col_end=int(d['col_end']))


@dataclass
class PositionedLinkOccurrence:
    """One on-screen occurrence of canonical `links[link_idx]`."""
    link_idx: int
    badge_row: int
    badge_col: int
    segments: list[VisualLinkSegment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            'link_idx': self.link_idx,
            'badge_row': self.badge_row,
            'badge_col': self.badge_col,
            'segments': [s.to_dict() for s in self.segments],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> 'PositionedLinkOccurrence':
        return cls(
            link_idx=int(d['link_idx']),
            badge_row=int(d['badge_row']),
            badge_col=int(d['badge_col']),
            segments=[VisualLinkSegment.from_dict(s) for s in (d.get('segments') or [])],
        )


@dataclass
class LinkEntry:
    """Canonical deduplicated link item."""
    index: int
    label: str
    url: str
    kind: str = 'url'  # 'url' or 'file'
    file_path: str = ''
    start_line: int | None = None
    end_line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'index': self.index,
            'label': self.label,
            'url': self.url,
            'kind': self.kind,
            'file_path': self.file_path,
            'start_line': self.start_line,
            'end_line': self.end_line,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> 'LinkEntry':
        sl = d.get('start_line')
        el = d.get('end_line')
        return cls(
            index=int(d.get('index', 0)),
            label=str(d.get('label', '')),
            url=str(d.get('url', '')),
            kind=str(d.get('kind', 'url') or 'url'),
            file_path=str(d.get('file_path', '') or ''),
            start_line=int(sl) if isinstance(sl, int) else None,
            end_line=int(el) if isinstance(el, int) else None,
        )


@dataclass
class LinkPickerState:
    """Serialized state passed between Kitty's kitten dispatcher and `link_picker.py`."""
    cwd: str
    host: str
    plain_lines: list[str]
    links: list[LinkEntry]
    occurrences: list[PositionedLinkOccurrence]
    initial_mode: str = MODE_HINTS  # 'hints', 'list', 'list_search'

    def to_dict(self) -> dict[str, Any]:
        return {
            'version': 1,
            'cwd': self.cwd,
            'host': self.host,
            'initial_mode': self.initial_mode,
            'plain_lines': self.plain_lines,
            'links': [l.to_dict() for l in self.links],
            'occurrences': [o.to_dict() for o in self.occurrences],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> 'LinkPickerState':
        return cls(
            cwd=str(d.get('cwd') or '.'),
            host=str(d.get('host') or 'local'),
            initial_mode=str(d.get('initial_mode') or MODE_HINTS),
            plain_lines=[str(x) for x in (d.get('plain_lines') or [])],
            links=[LinkEntry.from_dict(x) for x in (d.get('links') or [])],
            occurrences=[PositionedLinkOccurrence.from_dict(x) for x in (d.get('occurrences') or [])],
        )


# --- Width, Unicode & URL Utilities ---

def is_viewport_too_small_for_modal(width: int, height: int) -> bool:
    return width < MIN_INLINE_MODAL_WIDTH or height < MIN_INLINE_MODAL_HEIGHT


def cluster_width(cluster: str) -> int:
    """Display width of a single grapheme cluster (handling VS16 emoji & combining marks)."""
    if not cluster:
        return 0
    first = cluster[0]
    if len(cluster) >= 2 and '\ufe0f' in cluster and ord(first) >= 0x80:
        w = tui_term.char_width(first)
        return max(2, w)
    return tui_term.char_width(first)


def iter_clusters(text: str) -> list[tuple[int, int, str, int]]:
    """Split `text` into `(start_idx, end_idx, cluster_str, display_width)` tuples."""
    out: list[tuple[int, int, str, int]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        end = i + 1
        while end < n:
            nxt = text[end]
            if nxt == '\ufe0f' or unicodedata.combining(nxt):
                end += 1
            elif nxt == '\u200d' and end + 1 < n:
                end += 2
            else:
                break
        cluster = text[i:end]
        out.append((i, end, cluster, cluster_width(cluster)))
        i = end
    return out


def display_width(text: str) -> int:
    return sum(w for _, _, _, w in iter_clusters(text))


def truncate_right(text: str, max_w: int, ellipsis: str = '…') -> str:
    if max_w <= 0:
        return ''
    if display_width(text) <= max_w:
        return text
    ell_w = display_width(ellipsis)
    if max_w <= ell_w:
        return ellipsis[:max_w]
    budget = max_w - ell_w
    parts: list[str] = []
    used = 0
    for _, _, cluster, w in iter_clusters(text):
        if used + w > budget:
            break
        parts.append(cluster)
        used += w
    return ''.join(parts) + ellipsis


def truncate_left_path(text: str, max_w: int) -> str:
    """Left-truncate a file path (`…/src/main.py:42`) keeping filename and line numbers visible."""
    if display_width(text) <= max_w:
        return text
    if max_w <= 1:
        return '…'
    budget = max_w - 1
    clusters = iter_clusters(text)
    used = 0
    start_idx = len(text)
    for c_start, _c_end, _cl, w in reversed(clusters):
        eff_w = max(w, 1 if not text[c_start].isprintable() else w)
        if used + eff_w > budget:
            break
        used += eff_w
        start_idx = c_start
    suffix = text[start_idx:]
    preceded_by_slash = start_idx > 0 and text[start_idx - 1] == '/'
    if not preceded_by_slash:
        slash_pos = suffix.find('/')
        if slash_pos >= 0:
            snapped = suffix[slash_pos:]
            if display_width(snapped) >= min(12, budget):
                return f'…{snapped}'
    return f'…{suffix}'


def format_picker_label(label: str, max_w: int) -> str:
    trimmed = label.strip()
    if display_width(trimmed) <= max_w:
        return trimmed
    if '/' in trimmed and ' ' not in trimmed:
        return truncate_left_path(trimmed, max_w)
    return truncate_right(trimmed, max_w).rstrip()


def format_picker_url(url: str, max_w: int) -> str:
    trimmed = url.strip()
    if display_width(trimmed) <= max_w:
        return trimmed
    if trimmed.lower().startswith('file://'):
        prefix = trimmed[:7]
        if max_w > len(prefix) + 8:
            return prefix + truncate_left_path(trimmed[7:], max_w - len(prefix))
        return truncate_left_path(trimmed, max_w)
    return truncate_right(trimmed, max_w).rstrip()


def shorten_url(url: str) -> str:
    s = url.strip()
    low = s.lower()
    if low.startswith('https://'):
        s = s[8:]
    elif low.startswith('http://'):
        s = s[7:]
    elif low.startswith('file://'):
        s = s[7:]
    if len(s) > 48:
        return s[:45] + '...'
    return s


def is_noise_url(url: str) -> bool:
    u = (url or '').strip().lower()
    if not u:
        return True
    if u in ('about:blank', '#'):
        return True
    if u.startswith(('mailto:', 'javascript:', 'cid:', 'data:')):
        return True
    return False


def format_osc8(url: str, text: str) -> str:
    clean_url = ''.join(ch for ch in url if ord(ch) >= 0x20 and ord(ch) != 0x7F)
    return f'\033]8;;{clean_url}\033\\{text}\033]8;;\033\\'


def strip_trailing_url_punct(raw: str) -> str:
    """Trim trailing sentence punctuation while preserving balanced parentheses/brackets."""
    s = raw
    while s:
        last = s[-1]
        if last in '.,;:!?\'"><`':
            s = s[:-1]
            continue
        if last == ')' and s.count(')') > s.count('('):
            s = s[:-1]
            continue
        if last == ']' and s.count(']') > s.count('['):
            s = s[:-1]
            continue
        if last == '}' and s.count('}') > s.count('{'):
            s = s[:-1]
            continue
        break
    return s


def parse_file_uri(url: str) -> tuple[str, int | None, int | None] | None:
    """Parse `file://[host]/path[#L42[-L50] | :42[-50]]` into `(path, start_line, end_line)`."""
    low = url.lower()
    if not low.startswith('file://'):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    raw_path = unquote(parsed.path or '')
    if not raw_path or raw_path.endswith('/'):
        return None

    start_line: int | None = None
    end_line: int | None = None
    frag = (parsed.fragment or '').strip()
    if frag:
        m = re.match(r'^[Ll]?(\d+)(?:-[Ll]?(\d+))?', frag)
        if m:
            s_val = int(m.group(1))
            if s_val > 0:
                start_line = s_val
            if m.group(2):
                e_val = int(m.group(2))
                if e_val > 0:
                    end_line = e_val

    if start_line is None:
        lm = _LINE_SUFFIX_RE.match(raw_path)
        if lm and lm.group(1):
            raw_path = lm.group(1)
            s_val = int(lm.group(2))
            if s_val > 0:
                start_line = s_val
            if lm.group(3):
                e_val = int(lm.group(3))
                if e_val > 0:
                    end_line = e_val

    if not raw_path or raw_path.endswith('/'):
        return None
    return (raw_path, start_line, end_line)


def is_valid_code_filename(basename: str) -> bool:
    if not basename:
        return False
    if basename in _KNOWN_CODE_BASENAMES:
        return True
    if '.' in basename:
        ext = basename.rsplit('.', 1)[1].lower()
        return ext in _KNOWN_CODE_EXTENSIONS
    return False


def _looks_like_domain_prefix(path: str) -> bool:
    if path.startswith(('/', '~/', './', '../')):
        return False
    first = path.split('/', 1)[0].lower()
    if '.' not in first:
        return False
    tld = first.rsplit('.', 1)[1]
    return tld in _COMMON_DOMAIN_TLDS


def resolve_file_path_against_cwd(path: str, cwd: str = '') -> str:
    """Normalize a relative or `~` file path against `cwd` (without requiring local existence)."""
    clean = (path or '').strip()
    if not clean:
        return ''
    if clean.startswith('/'):
        return os.path.normpath(clean)
    if clean.startswith('~/'):
        return clean
    if cwd and cwd not in ('.', ''):
        return os.path.normpath(os.path.join(cwd, clean))
    return clean


def parse_file_pointer_token(
    raw: str,
    *,
    cwd: str = '',
) -> tuple[str, str, str, str, int | None, int | None] | None:
    """Validate a plain-text file/code pointer token.

    Returns `(trimmed_token, label, canonical_url, file_path, start_line, end_line)` or `None`.
    """
    token = raw.rstrip('.,;:)>]`\'"')
    if not token or token.endswith('/'):
        return None
    start_line: int | None = None
    end_line: int | None = None
    lm = _LINE_SUFFIX_RE.match(token)
    if lm:
        raw_path = lm.group(1)
        s_val = int(lm.group(2))
        start_line = s_val if s_val > 0 else None
        if lm.group(3):
            e_val = int(lm.group(3))
            end_line = e_val if e_val > 0 else None
    else:
        raw_path = token

    if not raw_path or raw_path.endswith('/') or '/' not in raw_path:
        return None
    if _looks_like_domain_prefix(raw_path):
        return None
    basename = raw_path.rsplit('/', 1)[1]
    if not is_valid_code_filename(basename):
        return None
    # Require explicit `:line`, explicit root prefix (`/`, `~/`, `./`, `../`), or >= 2 slashes
    # so casual two-word `foo/bar` tokens without line numbers are never false positives.
    has_explicit_root = raw_path.startswith(('/', '~/', './', '../'))
    if start_line is None and not has_explicit_root and raw_path.count('/') < 2:
        return None

    resolved_path = resolve_file_path_against_cwd(raw_path, cwd)
    line_frag = ''
    if start_line is not None:
        if end_line is not None and end_line > start_line:
            label = f'{raw_path}:{start_line}-{end_line}'
            line_frag = f'#L{start_line}-L{end_line}'
        else:
            label = f'{raw_path}:{start_line}'
            line_frag = f'#L{start_line}'
    else:
        label = raw_path

    if resolved_path.startswith('/'):
        canonical_url = f'file://{resolved_path}{line_frag}'
    else:
        canonical_url = label
    return (token, label, canonical_url, raw_path, start_line, end_line)


def link_badge(entry: LinkEntry) -> tuple[str, str]:
    """Return `(badge_text, palette_color_name)` for a generic link entry."""
    if entry.kind == 'file':
        target_name = (entry.file_path or entry.label).rsplit('/', 1)[-1]
        target_name = target_name.split(':', 1)[0].split('#', 1)[0]
        ext = target_name.rsplit('.', 1)[1].lower() if '.' in target_name else ''
        if ext in _IMAGE_EXTENSIONS:
            return (' IMG ', 'flamingo')
        if ext in _DOC_EXTENSIONS:
            return (' DOC ', 'teal')
        return (' CODE ', 'mauve')

    url = entry.url.strip()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return (' LINK ', 'sky')
    host = (parsed.hostname or '').lower()
    path = parsed.path or ''
    path_low = path.lower()

    if any(path_low.endswith(f'.{ext}') for ext in _IMAGE_EXTENSIONS):
        return (' IMG ', 'flamingo')
    if _PR_PATH_RE.search(path):
        return (' PR ', 'peach')
    if _ISSUE_PATH_RE.search(path):
        return (' ISSUE ', 'blue')
    if host in ('meet.google.com', 'zoom.us', 'meet.jit.si', 'teams.microsoft.com') or host.endswith('.zoom.us'):
        return (' MEET ', 'green')
    if (
        host in ('docs.google.com', 'notion.so', 'developer.mozilla.org')
        or host.endswith(('.notion.site', '.readthedocs.io', '.readthedocs.org'))
        or path_low.endswith(('.md', '.mdx', '.pdf'))
    ):
        return (' DOC ', 'teal')
    return (' LINK ', 'sky')


def copy_text_for_entry(
    entry: LinkEntry,
    *,
    prefer_resolved: bool,
    cwd: str = '',
    host: str = 'local',
) -> str:
    """Return the string copied by `y` (`prefer_resolved=False`) or `Y` (`prefer_resolved=True`)."""
    if entry.kind == 'file':
        raw_p = entry.file_path or entry.label
        line_suf = ''
        if entry.start_line is not None:
            if entry.end_line is not None and entry.end_line > entry.start_line:
                line_suf = f':{entry.start_line}-{entry.end_line}'
            else:
                line_suf = f':{entry.start_line}'
        if prefer_resolved:
            resolved = resolve_file_path_against_cwd(raw_p, cwd)
            is_local = (not host) or host.strip().lower() in ('local', 'localhost')
            if is_local and resolved.startswith('~/'):
                resolved = os.path.expanduser(resolved)
            return f'{resolved}{line_suf}'
        return f'{raw_p}{line_suf}'
    return entry.url.strip()


# --- Screen Scanning & Positioned Link Extraction ---

@dataclass
class _ScannedChar:
    str_start: int
    str_end: int
    col_start: int
    col_end: int
    underlined: bool
    osc8_covered: bool


@dataclass
class _ScannedRow:
    plain: str
    chars: list[_ScannedChar]
    first_vis_underlined: bool
    last_vis_underlined: bool
    max_col_end: int
    soft_wrapped: bool


@dataclass
class _Osc8Run:
    row: int
    col_start: int
    col_end: int
    char_start_idx: int
    char_end_idx: int
    url: str
    osc_id: str
    text: str


def _apply_sgr_underline(params: str, underline_on: bool) -> bool:
    if not params:
        return False
    parts = params.split(';')
    idx = 0
    n = len(parts)
    while idx < n:
        tok = parts[idx]
        head = tok.split(':', 1)[0]
        if head in ('38', '48', '58'):
            if ':' in tok:
                idx += 1
            elif idx + 1 < n and parts[idx + 1] == '5':
                idx += 3
            elif idx + 1 < n and parts[idx + 1] == '2':
                idx += 5
            else:
                idx += 1
        elif head in ('', '0'):
            underline_on = False
            idx += 1
        elif head == '4':
            sub = tok.split(':', 2)[1] if ':' in tok else ''
            underline_on = (sub != '0')
            idx += 1
        elif head == '24':
            underline_on = False
            idx += 1
        else:
            idx += 1
    return underline_on


def split_raw_screen_rows(raw_screen: str, *, wrap_markers: bool = False) -> list[tuple[str, bool]]:
    """Split raw captured screen text into `(raw_line, soft_wrapped)` tuples.

    When `wrap_markers=True` (Kitty `as_text(as_ansi=True, add_history=False, add_wrap_markers=True)`):
    Kitty terminates every visual row with `\\r`, adding `\\n` only on hard line breaks
    (so `\\r` alone indicates the row soft-wrapped onto the next visual row).
    """
    if not raw_screen:
        return []
    if wrap_markers:
        parts = raw_screen.split('\r')
        if parts and parts[-1] in ('', '\n'):
            parts.pop()
        rows: list[tuple[str, bool]] = []
        for idx, part in enumerate(parts):
            if idx > 0:
                if part.startswith('\n'):
                    part = part[1:]
                else:
                    prev_text, _ = rows[-1]
                    rows[-1] = (prev_text, True)
            rows.append((part, False))
        return rows

    trimmed = raw_screen[:-1] if raw_screen.endswith('\n') else raw_screen
    return [(ln.rstrip('\r'), False) for ln in trimmed.split('\n')]


def _parse_osc8_params_id(params: str) -> str:
    for part in params.split(':'):
        if part.startswith('id='):
            return part[3:]
    return ''


def scan_visual_screen_rows(
    raw_screen: str,
    *,
    wrap_markers: bool = False,
) -> tuple[list[_ScannedRow], list[_Osc8Run]]:
    """Parse ANSI SGR underline state and OSC 8 hyperlinks while preserving exact 1:1 cell columns."""
    raw_rows = split_raw_screen_rows(raw_screen, wrap_markers=wrap_markers)
    if not raw_rows:
        return ([], [])

    rows_out: list[_ScannedRow] = []
    osc8_runs: list[_Osc8Run] = []
    underline_on = False
    active_osc8_url: str | None = None
    active_osc8_id: str = ''

    for row_idx, (line, soft_wrapped) in enumerate(raw_rows):
        i = 0
        n = len(line)
        col = 0
        plain_parts: list[str] = []
        plain_len = 0
        chars: list[_ScannedChar] = []
        first_vis: bool | None = None
        last_vis: bool | None = None
        open_run_idx: int | None = None

        while i < n:
            ch = line[i]
            if ch == '\x1b':
                if i + 1 < n and line[i + 1] == '[':
                    i += 2
                    start = i
                    while i < n and not (0x40 <= ord(line[i]) <= 0x7E):
                        i += 1
                    if i < n:
                        final = line[i]
                        params = line[start:i]
                        if final == 'm':
                            underline_on = _apply_sgr_underline(params, underline_on)
                        elif final == 'C':
                            count = int(params) if params.isdigit() else 1
                            count = max(1, min(1024, count))
                            for _ in range(count):
                                s_start = plain_len
                                plain_parts.append(' ')
                                plain_len += 1
                                chars.append(_ScannedChar(s_start, plain_len, col, col + 1, False, False))
                                col += 1
                            open_run_idx = None
                        i += 1
                    continue
                if i + 1 < n and line[i + 1] == ']':
                    i += 2
                    osc_start = i
                    osc_end = n
                    while i < n:
                        if line[i] == '\x07':
                            osc_end = i
                            i += 1
                            break
                        if line[i] == '\x1b' and i + 1 < n and line[i + 1] == '\\':
                            osc_end = i
                            i += 2
                            break
                        i += 1
                    payload = line[osc_start:osc_end]
                    if payload.startswith('8;'):
                        rest = payload[2:]
                        if ';' in rest:
                            osc_params, url_part = rest.split(';', 1)
                            u = url_part.strip()
                            open_run_idx = None
                            if not u or is_noise_url(u):
                                active_osc8_url = None
                                active_osc8_id = ''
                            else:
                                active_osc8_url = u
                                active_osc8_id = _parse_osc8_params_id(osc_params)
                    continue
                if i + 2 < n and line[i + 1] == '(':
                    i += 3
                    continue
                if i + 1 < n and line[i + 1] in ('P', '_', '^', 'X'):
                    i += 2
                    while i < n:
                        if line[i] == '\x1b' and i + 1 < n and line[i + 1] == '\\':
                            i += 2
                            break
                        i += 1
                    continue
                i += 1
                continue

            cp = ord(ch)
            if cp in (0x0E, 0x0F):
                i += 1
                continue
            if cp < 0x20 and ch != '\t':
                i += 1
                continue
            if cp == 0x7F:
                i += 1
                continue

            if ch == '\t':
                cluster = ' '
                cell_w = 1
                i += 1
            else:
                end = i + 1
                while end < n:
                    nxt = line[end]
                    if nxt == '\ufe0f' or unicodedata.combining(nxt):
                        end += 1
                    elif nxt == '\u200d' and end + 1 < n:
                        end += 2
                    else:
                        break
                cluster = line[i:end]
                cell_w = cluster_width(cluster)
                i = end

            s_start = plain_len
            plain_parts.append(cluster)
            plain_len += len(cluster)
            col_start = col
            col_end = col + cell_w
            col = col_end

            if not cluster.isspace() and cluster not in _BOX_BORDER_CHARS:
                if first_vis is None:
                    first_vis = underline_on
                last_vis = underline_on

            in_osc8 = active_osc8_url is not None and cell_w > 0
            char_idx = len(chars)
            chars.append(_ScannedChar(s_start, plain_len, col_start, col_end, underline_on, in_osc8))

            if active_osc8_url is not None:
                if cell_w > 0:
                    if open_run_idx is not None:
                        run = osc8_runs[open_run_idx]
                        run.col_end = col_end
                        run.char_end_idx = char_idx + 1
                        run.text += cluster
                    else:
                        osc8_runs.append(_Osc8Run(
                            row=row_idx,
                            col_start=col_start,
                            col_end=col_end,
                            char_start_idx=char_idx,
                            char_end_idx=char_idx + 1,
                            url=active_osc8_url,
                            osc_id=active_osc8_id,
                            text=cluster,
                        ))
                        open_run_idx = len(osc8_runs) - 1
            else:
                open_run_idx = None

        plain = ''.join(plain_parts)
        max_col_end = 0
        for c in reversed(chars):
            if not plain[c.str_start:c.str_end].isspace():
                max_col_end = c.col_end
                break
        rows_out.append(_ScannedRow(
            plain=plain,
            chars=chars,
            first_vis_underlined=bool(first_vis),
            last_vis_underlined=bool(last_vis),
            max_col_end=max_col_end,
            soft_wrapped=soft_wrapped,
        ))

    return (rows_out, osc8_runs)


def _only_gap_separators_between(
    rows: list[_ScannedRow],
    r1: int,
    char_end_1: int,
    r2: int,
    char_start_2: int,
    allow_punct: bool = True,
) -> bool:
    if r1 >= len(rows) or r2 >= len(rows) or r2 < r1 or r2 > r1 + 1:
        return False

    def _is_sep(s: str) -> bool:
        for ch in s:
            if ch.isspace() or ch in _BOX_BORDER_CHARS:
                continue
            if allow_punct and ch in _GAP_PUNCT_CHARS:
                continue
            return False
        return True

    if r1 == r2:
        row = rows[r1]
        if char_end_1 > char_start_2 or char_start_2 > len(row.chars):
            return False
        return all(_is_sep(row.plain[c.str_start:c.str_end]) for c in row.chars[char_end_1:char_start_2])

    row_a = rows[r1]
    row_b = rows[r2]
    if char_end_1 > len(row_a.chars) or char_start_2 > len(row_b.chars):
        return False
    return (
        all(_is_sep(row_a.plain[c.str_start:c.str_end]) for c in row_a.chars[char_end_1:])
        and all(_is_sep(row_b.plain[c.str_start:c.str_end]) for c in row_b.chars[:char_start_2])
    )


def _push_segment_merged(segments: list[VisualLinkSegment], seg: VisualLinkSegment) -> None:
    if seg.col_end <= seg.col_start:
        return
    if segments and segments[-1].row == seg.row and seg.col_start <= segments[-1].col_end:
        segments[-1].col_end = max(segments[-1].col_end, seg.col_end)
        return
    segments.append(seg)


def _range_to_segments(
    cell_map: list[tuple[int, int, int] | None],
    start: int,
    end: int,
) -> tuple[int, int, list[VisualLinkSegment]] | None:
    segments: list[VisualLinkSegment] = []
    badge: tuple[int, int] | None = None
    clamped_end = min(end, len(cell_map))
    for entry in cell_map[start:clamped_end]:
        if entry is None:
            continue
        row, col_start, col_end = entry
        if col_end <= col_start:
            continue
        if badge is None:
            badge = (row, col_start)
        _push_segment_merged(segments, VisualLinkSegment(row, col_start, col_end))
    if badge is None:
        return None
    return (badge[0], badge[1], segments)


def _extract_open_url_token(line: str) -> str | None:
    parts = line.split()
    if not parts:
        return None
    last_tok = parts[-1]
    if '](' in last_tok:
        last_tok = last_tok.rsplit('](', 1)[1]
    tok = last_tok.lstrip('([<"\'`')
    if not tok or tok[-1] in ')]>"\'`':
        return None
    if _URL_SCHEME_RE.match(tok):
        return tok
    return None


def _extract_open_url_closing_delim(line: str) -> str | None:
    parts = line.split()
    if not parts:
        return None
    last_tok = parts[-1]
    if '](' in last_tok:
        return ')'
    first = last_tok[0]
    if first == '(':
        return ')'
    if first == '[':
        return ']'
    if first == '<':
        return '>'
    return None


def _is_url_continuation_line(
    prev_url: str,
    prev_unclosed_delim: str | None,
    trimmed_start: str,
    sgr_continued: bool,
) -> bool:
    parts = trimmed_start.split()
    if not parts:
        return False
    first_tok = parts[0]
    if not first_tok or _URL_SCHEME_RE.match(first_tok) or first_tok[0] in '[("<\'`':
        return False
    clean = first_tok.rstrip('.,;:)]>"\'`')
    if not clean or clean in ('-', '*', '+', '•', '–', '—'):
        return False
    allowed = set('-_./:;=&#?%~+@')
    if not all(c.isalnum() and ord(c) < 128 or c in allowed for c in clean):
        return False
    if not any(c.isalnum() and ord(c) < 128 for c in clean):
        return False

    if prev_unclosed_delim is not None:
        if first_tok.rstrip('.,;:!?').endswith(prev_unclosed_delim):
            return True

    if prev_url and prev_url[-1] in '/-?&=#;_~%:':
        return True
    if '://' in prev_url:
        rest = prev_url.split('://', 1)[1]
        if '/' not in rest and '.' not in rest:
            return True

    if sgr_continued:
        return True

    if (
        clean[0] in '/?&#;=_~%'
        or (clean[0] in '-.' and len(clean) > 1)
        or any(tok in clean for tok in ('?l=', ';l=', '#L', '?', '&', '=', '_'))
    ):
        return True

    if '/' in clean:
        return any(c.isdigit() or c in '.-_:;' for c in clean)

    has_lower = any('a' <= c <= 'z' for c in clean)
    has_digit = any(c.isdigit() for c in clean)
    is_ordinal = len(clean) <= 4 and clean[0].isdigit() and clean.endswith(('st', 'nd', 'rd', 'th'))
    if has_lower and has_digit and not is_ordinal:
        return True
    if prev_url and prev_url[-1].isdigit() and clean.isdigit():
        return True
    return False


def _is_open_code_path_at_margin(line: str) -> bool:
    parts = line.split()
    if not parts:
        return False
    tok = parts[-1].lstrip('([<"\'`@')
    if len(tok) < 4 or '/' not in tok:
        return False
    return all((c.isalnum() and ord(c) < 128) or c in '_./-:+~' for c in tok)


def _is_code_path_continuation(tok: str) -> bool:
    clean = tok.rstrip('.,;:)]>`\'')
    return bool(clean) and all((c.isalnum() and ord(c) < 128) or c in '_./-:+~' for c in clean)


@dataclass
class _MaskedRow:
    text: str
    char_cells: list[tuple[int, int, int] | None]
    first_underlined: bool
    last_underlined: bool
    reached_right_margin: bool
    starts_at_col_zero: bool
    soft_wrapped: bool


def _build_masked_rows(rows: list[_ScannedRow], pane_width: int | None) -> list[_MaskedRow]:
    pw = pane_width or 0
    out: list[_MaskedRow] = []
    for row_idx, r in enumerate(rows):
        text_parts: list[str] = []
        char_cells: list[tuple[int, int, int] | None] = []
        for c in r.chars:
            if c.osc8_covered:
                spaces = max(1, c.col_end - c.col_start)
                for k in range(spaces):
                    text_parts.append(' ')
                    cs = c.col_start + k
                    char_cells.append((row_idx, cs, cs + 1))
            else:
                sl = r.plain[c.str_start:c.str_end]
                text_parts.append(sl)
                for _ in range(len(sl)):
                    char_cells.append((row_idx, c.col_start, c.col_end))
        text = ''.join(text_parts)
        starts_at_col_zero = bool(text) and not text[0].isspace()
        reached_right_margin = pw >= 20 and (r.max_col_end + 1) >= pw
        out.append(_MaskedRow(
            text=text,
            char_cells=char_cells,
            first_underlined=r.first_vis_underlined,
            last_underlined=r.last_vis_underlined,
            reached_right_margin=reached_right_margin,
            starts_at_col_zero=starts_at_col_zero,
            soft_wrapped=r.soft_wrapped,
        ))
    return out


def _build_stitched_buffer(
    masked_rows: list[_MaskedRow],
) -> tuple[str, list[tuple[int, int, int] | None]]:
    if not masked_rows:
        return ('', [])

    out_parts: list[str] = []
    out_cells: list[tuple[int, int, int] | None] = []
    deferred_left_cols: list[tuple[str, list[tuple[int, int, int] | None]]] = []

    in_wrapped_url = False
    in_hard_wrapped_path = False
    prev_underlined = False
    prev_reached_margin = False
    prev_soft_wrapped = False

    def _current_tail() -> str:
        # Examine only the latest logical line for open URL / path heuristics
        buf = ''.join(out_parts[-4:]) if len(out_parts) > 4 else ''.join(out_parts)
        nl = buf.rfind('\n')
        return buf[nl + 1:] if nl >= 0 else buf

    for idx, row in enumerate(masked_rows):
        if idx > 0 and prev_soft_wrapped:
            # Exact terminal soft-wrap from Kitty: join directly without breaking tokens.
            out_parts.append(row.text)
            out_cells.extend(row.char_cells)
            tail = _current_tail()
            in_wrapped_url = _extract_open_url_token(tail) is not None
            in_hard_wrapped_path = (not in_wrapped_url) and row.reached_right_margin and _is_open_code_path_at_margin(tail)
            prev_underlined = row.last_underlined
            prev_reached_margin = row.reached_right_margin
            prev_soft_wrapped = row.soft_wrapped
            continue

        # Trim trailing spaces/box-borders ONLY if row isn't itself soft-wrapped onto the next row.
        if row.soft_wrapped:
            trimmed_end = row.text
        else:
            trimmed_end = row.text.rstrip(_TRIM_BORDER_CHARS)
        trimmed_end_len = len(trimmed_end)
        trimmed_start = trimmed_end.lstrip(_TRIM_BORDER_CHARS)
        start_off = trimmed_end_len - len(trimmed_start)

        if idx > 0 and in_hard_wrapped_path and prev_reached_margin and row.starts_at_col_zero:
            cont_tok = trimmed_start.split(None, 1)[0] if trimmed_start.split() else ''
            if _is_code_path_continuation(cont_tok):
                out_parts.append(trimmed_start)
                out_cells.extend(row.char_cells[start_off:trimmed_end_len])
                tail = _current_tail()
                in_wrapped_url = _extract_open_url_token(tail) is not None
                in_hard_wrapped_path = row.reached_right_margin and _is_open_code_path_at_margin(tail)
                prev_underlined = row.last_underlined
                prev_reached_margin = row.reached_right_margin
                prev_soft_wrapped = row.soft_wrapped
                continue

        if idx > 0 and in_wrapped_url:
            sgr_continued = (
                (prev_underlined and row.first_underlined)
                or (prev_reached_margin and row.starts_at_col_zero)
            )
            tail = _current_tail()
            prev_url = _extract_open_url_token(tail) or ''
            prev_delim = _extract_open_url_closing_delim(tail)
            has_col_sep = any(ch in '│┃║' for ch in masked_rows[idx - 1].text) and any(
                ch in '│┃║' for ch in trimmed_end
            )
            if not has_col_sep and prev_url and _is_url_continuation_line(
                prev_url, prev_delim, trimmed_start, sgr_continued
            ):
                out_parts.append(trimmed_start)
                out_cells.extend(row.char_cells[start_off:trimmed_end_len])
                tail = _current_tail()
                in_wrapped_url = _extract_open_url_token(tail) is not None
                in_hard_wrapped_path = False
                prev_underlined = row.last_underlined
                prev_reached_margin = row.reached_right_margin
                prev_soft_wrapped = row.soft_wrapped
                continue

            if has_col_sep and prev_url:
                sep_pos = max(trimmed_end.rfind('│'), trimmed_end.rfind('┃'), trimmed_end.rfind('║'))
                if sep_pos >= 0:
                    left_part = trimmed_end[:sep_pos]
                    right_part = trimmed_end[sep_pos + 1:]
                    right_trimmed = right_part.lstrip()
                    right_off = sep_pos + 1 + (len(right_part) - len(right_trimmed))
                    if _is_url_continuation_line(prev_url, prev_delim, right_trimmed, False):
                        out_parts.append(right_trimmed)
                        out_cells.extend(row.char_cells[right_off:trimmed_end_len])
                        if left_part.strip():
                            deferred_left_cols.append((left_part, row.char_cells[:sep_pos]))
                        tail = _current_tail()
                        in_wrapped_url = _extract_open_url_token(tail) is not None
                        in_hard_wrapped_path = False
                        prev_underlined = row.last_underlined
                        prev_reached_margin = row.reached_right_margin
                        prev_soft_wrapped = row.soft_wrapped
                        continue

        if idx > 0:
            out_parts.append('\n')
            out_cells.append(None)
        out_parts.append(trimmed_end)
        out_cells.extend(row.char_cells[:trimmed_end_len])
        in_wrapped_url = _extract_open_url_token(trimmed_end) is not None
        in_hard_wrapped_path = (
            (not in_wrapped_url)
            and row.reached_right_margin
            and _is_open_code_path_at_margin(trimmed_end)
        )
        prev_underlined = row.last_underlined
        prev_reached_margin = row.reached_right_margin
        prev_soft_wrapped = row.soft_wrapped

    for left_col, left_cells in deferred_left_cols:
        out_parts.append('\n')
        out_cells.append(None)
        out_parts.append(left_col)
        out_cells.extend(left_cells)

    return (''.join(out_parts), out_cells)


def _canonical_dedup_key(entry: LinkEntry, cwd: str = '') -> tuple[str, ...]:
    if entry.kind == 'file':
        norm_p = resolve_file_path_against_cwd(entry.file_path, cwd)
        return ('file', norm_p, str(entry.start_line or ''))
    return ('url', entry.url.strip())


def _is_generic_url_label(label: str, url: str) -> bool:
    l = label.strip()
    if not l:
        return True
    if l.lower() == url.strip().lower() or l == shorten_url(url):
        return True
    if _URL_SCHEME_RE.match(l):
        return True
    return False


def _register_or_find_link(
    links: list[LinkEntry],
    key_to_idx: dict[tuple[str, ...], int],
    *,
    label: str,
    url: str,
    kind: str = 'url',
    file_path: str = '',
    start_line: int | None = None,
    end_line: int | None = None,
    cwd: str = '',
) -> int | None:
    clean_url = (url or '').strip()
    if not clean_url or is_noise_url(clean_url):
        return None
    eff_label = (label or '').strip() or shorten_url(clean_url)
    cand = LinkEntry(
        index=len(links) + 1,
        label=eff_label,
        url=clean_url,
        kind=kind,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
    )
    dkey = _canonical_dedup_key(cand, cwd)
    existing_idx = key_to_idx.get(dkey)
    if existing_idx is not None:
        existing = links[existing_idx]
        # Upgrade bare-URL label if we now have a descriptive OSC 8 / Markdown label.
        if _is_generic_url_label(existing.label, existing.url) and not _is_generic_url_label(eff_label, clean_url):
            existing.label = eff_label
        return existing_idx
    idx = len(links)
    links.append(cand)
    key_to_idx[dkey] = idx
    return idx


def extract_positioned_links(
    raw_screen: str,
    *,
    pane_width: int | None = None,
    wrap_markers: bool = False,
    cwd: str = '',
) -> tuple[list[str], list[LinkEntry], list[PositionedLinkOccurrence]]:
    """Extract plain lines, deduplicated `LinkEntry`s, and positioned `(row, col)` occurrences."""
    scanned_rows, osc8_runs = scan_visual_screen_rows(raw_screen, wrap_markers=wrap_markers)
    plain_lines = [r.plain for r in scanned_rows]
    if not scanned_rows:
        return ([], [], [])

    links: list[LinkEntry] = []
    key_to_idx: dict[tuple[str, ...], int] = {}
    occurrences: list[PositionedLinkOccurrence] = []

    # 1. Coalesce consecutive OSC 8 runs sharing a target across whitespace / borders / wraps.
    # Each group: [url, osc_id, label_raw, last_row, last_char_end, segments]
    grouped_osc8: list[list[Any]] = []
    for run in osc8_runs:
        trimmed = run.text.strip()
        can_merge = False
        is_direct_soft_wrap = False
        if grouped_osc8:
            prev = grouped_osc8[-1]
            prev_url, prev_id, _prev_raw, prev_row, prev_char_end, _segs = prev
            starts_new_row_url = run.row > prev_row and bool(_URL_SCHEME_RE.match(trimmed))
            same_url = (prev_url == run.url) and (not prev_id or not run.osc_id or prev_id == run.osc_id)
            if not starts_new_row_url and same_url:
                if (
                    run.row == prev_row + 1
                    and scanned_rows[prev_row].soft_wrapped
                    and prev_char_end == len(scanned_rows[prev_row].chars)
                    and run.char_start_idx == 0
                ):
                    can_merge = True
                    is_direct_soft_wrap = True
                elif _only_gap_separators_between(
                    scanned_rows, prev_row, prev_char_end, run.row, run.char_start_idx, True
                ):
                    can_merge = True

        if can_merge:
            prev = grouped_osc8[-1]
            if is_direct_soft_wrap:
                prev[2] = prev[2] + run.text
            elif trimmed and trimmed != run.url and trimmed != shorten_url(run.url):
                cur_lbl = prev[2].strip()
                if cur_lbl and not cur_lbl.endswith(('/', '-')):
                    prev[2] = cur_lbl + ' ' + trimmed
                else:
                    prev[2] = cur_lbl + trimmed
            prev[3] = run.row
            prev[4] = run.char_end_idx
            _push_segment_merged(prev[5], VisualLinkSegment(run.row, run.col_start, run.col_end))
        else:
            grouped_osc8.append([
                run.url,
                run.osc_id,
                run.text,
                run.row,
                run.char_end_idx,
                [VisualLinkSegment(run.row, run.col_start, run.col_end)],
            ])

    for url, _osc_id, raw_label, _lr, _lce, segments in grouped_osc8:
        if not segments:
            continue
        label_clean = ' '.join(raw_label.strip().split())
        parsed_file = parse_file_uri(url)
        if parsed_file is not None:
            fpath, s_line, e_line = parsed_file
            if not label_clean or _is_generic_url_label(label_clean, url):
                if s_line is not None:
                    label_clean = f'{fpath}:{s_line}-{e_line}' if (e_line and e_line > s_line) else f'{fpath}:{s_line}'
                else:
                    label_clean = fpath
            l_idx = _register_or_find_link(
                links, key_to_idx,
                label=label_clean, url=url, kind='file',
                file_path=fpath, start_line=s_line, end_line=e_line, cwd=cwd,
            )
        else:
            if not label_clean or _is_generic_url_label(label_clean, url):
                label_clean = shorten_url(url)
            l_idx = _register_or_find_link(
                links, key_to_idx,
                label=label_clean, url=url, kind='url', cwd=cwd,
            )
        if l_idx is not None:
            first_seg = segments[0]
            occurrences.append(PositionedLinkOccurrence(
                link_idx=l_idx,
                badge_row=first_seg.row,
                badge_col=first_seg.col_start,
                segments=segments,
            ))

    # 2. Build masked & stitched plain buffer with per-char cell coordinate mapping.
    masked_rows = _build_masked_rows(scanned_rows, pane_width)
    stitched, cell_map = _build_stitched_buffer(masked_rows)
    claimed = [False] * len(stitched)

    def _is_unclaimed(s: int, e: int) -> bool:
        return 0 <= s < e <= len(claimed) and not any(claimed[s:e])

    def _mark_claimed(s: int, e: int) -> None:
        for k in range(s, min(e, len(claimed))):
            claimed[k] = True

    # 2a. Markdown `[label](url)` links.
    for m in _MD_LINK_RE.finditer(stitched):
        s_pos, e_pos = m.start(), m.end()
        if not _is_unclaimed(s_pos, e_pos):
            continue
        raw_label = m.group(1).strip()
        raw_target = strip_trailing_url_punct(m.group(2).strip())
        if not raw_target:
            continue
        parsed_file = parse_file_uri(raw_target)
        if parsed_file is not None:
            fpath, s_line, e_line = parsed_file
            lbl = raw_label if (raw_label and not _is_generic_url_label(raw_label, raw_target)) else fpath
            l_idx = _register_or_find_link(
                links, key_to_idx,
                label=lbl, url=raw_target, kind='file',
                file_path=fpath, start_line=s_line, end_line=e_line, cwd=cwd,
            )
        else:
            lbl = raw_label if (raw_label and not _is_generic_url_label(raw_label, raw_target)) else shorten_url(raw_target)
            l_idx = _register_or_find_link(
                links, key_to_idx, label=lbl, url=raw_target, kind='url', cwd=cwd,
            )
        if l_idx is not None:
            mapped = _range_to_segments(cell_map, s_pos, e_pos)
            if mapped is not None:
                _mark_claimed(s_pos, e_pos)
                occurrences.append(PositionedLinkOccurrence(l_idx, mapped[0], mapped[1], mapped[2]))

    # 2b. Plain `http(s)://` and `file://` URLs.
    for m in _PLAIN_URL_RE.finditer(stitched):
        url = strip_trailing_url_punct(m.group(0))
        if not url:
            continue
        s_pos = m.start()
        e_pos = s_pos + len(url)
        if not _is_unclaimed(s_pos, e_pos):
            continue
        parsed_file = parse_file_uri(url)
        if parsed_file is not None:
            fpath, s_line, e_line = parsed_file
            if s_line is not None:
                lbl = f'{fpath}:{s_line}-{e_line}' if (e_line and e_line > s_line) else f'{fpath}:{s_line}'
            else:
                lbl = fpath
            l_idx = _register_or_find_link(
                links, key_to_idx,
                label=lbl, url=url, kind='file',
                file_path=fpath, start_line=s_line, end_line=e_line, cwd=cwd,
            )
        else:
            l_idx = _register_or_find_link(
                links, key_to_idx, label=shorten_url(url), url=url, kind='url', cwd=cwd,
            )
        if l_idx is not None:
            mapped = _range_to_segments(cell_map, s_pos, e_pos)
            if mapped is not None:
                _mark_claimed(s_pos, e_pos)
                occurrences.append(PositionedLinkOccurrence(l_idx, mapped[0], mapped[1], mapped[2]))

    # 2c. Plain-text generic file / code pointers (`src/app.py:42`, `/etc/hosts`, `~/foo/bar.md:10`).
    for m in _FILE_PATH_RE.finditer(stitched):
        raw_tok = m.group(1)
        parsed = parse_file_pointer_token(raw_tok, cwd=cwd)
        if parsed is None:
            continue
        trimmed_tok, lbl, canon_url, fpath, s_line, e_line = parsed
        s_pos = m.start(1)
        e_pos = s_pos + len(trimmed_tok)
        if not _is_unclaimed(s_pos, e_pos):
            continue
        l_idx = _register_or_find_link(
            links, key_to_idx,
            label=lbl, url=canon_url, kind='file',
            file_path=fpath, start_line=s_line, end_line=e_line, cwd=cwd,
        )
        if l_idx is not None:
            mapped = _range_to_segments(cell_map, s_pos, e_pos)
            if mapped is not None:
                _mark_claimed(s_pos, e_pos)
                occurrences.append(PositionedLinkOccurrence(l_idx, mapped[0], mapped[1], mapped[2]))

    # 3. Sort occurrences in reading order and coalesce adjacent duplicates (e.g. `foo.py (file://...)`).
    occurrences.sort(key=lambda o: (o.badge_row, o.badge_col, o.link_idx))
    coalesced: list[PositionedLinkOccurrence] = []
    for occ in occurrences:
        should_merge = False
        if coalesced and coalesced[-1].link_idx == occ.link_idx and coalesced[-1].segments and occ.segments:
            prev_last = coalesced[-1].segments[-1]
            next_first = occ.segments[0]
            if prev_last.row < len(scanned_rows) and next_first.row < len(scanned_rows):
                pr = scanned_rows[prev_last.row]
                nr = scanned_rows[next_first.row]
                prev_char_end = next(
                    (idx for idx, c in enumerate(pr.chars) if c.col_start >= prev_last.col_end),
                    len(pr.chars),
                )
                next_char_start = next(
                    (idx for idx, c in enumerate(nr.chars) if c.col_end > next_first.col_start),
                    0,
                )
                next_starts_new_row_url = (
                    next_first.row > prev_last.row
                    and next_char_start < len(nr.chars)
                    and bool(_URL_SCHEME_RE.match(nr.plain[nr.chars[next_char_start].str_start:]))
                )
                if not next_starts_new_row_url and _only_gap_separators_between(
                    scanned_rows, prev_last.row, prev_char_end, next_first.row, next_char_start, True
                ):
                    should_merge = True
        if should_merge:
            for seg in occ.segments:
                _push_segment_merged(coalesced[-1].segments, seg)
        else:
            coalesced.append(occ)

    return (plain_lines, links, coalesced)


# --- Bottom-up Ordering & Prefix-Free Home-Row Hints ---

def generate_prefix_free_hints(count: int) -> list[str]:
    """Generate `count` strictly prefix-free Vimium hint codes using `HINT_ALPHABET`."""
    if count <= 0:
        return []
    radix = len(HINT_ALPHABET)
    hints = list(HINT_ALPHABET[:min(count, radix)])
    while len(hints) < count:
        deficit = count - len(hints)
        to_expand = min((deficit + (radix - 2)) // (radix - 1), len(hints))
        split_idx = len(hints) - to_expand
        parents = hints[split_idx:]
        del hints[split_idx:]
        for p_idx, parent in enumerate(parents):
            remaining_unexpanded = len(parents) - 1 - p_idx
            for ch in HINT_ALPHABET:
                if len(hints) + remaining_unexpanded >= count:
                    break
                hints.append(f'{parent}{ch}')
    return hints


def bottom_up_link_order(num_links: int, occurrences: list[PositionedLinkOccurrence]) -> list[int]:
    anchors: list[tuple[int, int] | None] = [None] * num_links
    for occ in occurrences:
        if 0 <= occ.link_idx < num_links:
            cand = (occ.badge_row, occ.badge_col)
            cur = anchors[occ.link_idx]
            if cur is None or cand[0] > cur[0] or (cand[0] == cur[0] and cand[1] < cur[1]):
                anchors[occ.link_idx] = cand
    indices = list(range(num_links))
    indices.sort(key=lambda idx: (
        -(anchors[idx][0] if anchors[idx] is not None else 0),
        anchors[idx][1] if anchors[idx] is not None else idx,
        idx,
    ))
    return indices


def sort_links_bottom_up(
    links: list[LinkEntry],
    occurrences: list[PositionedLinkOccurrence],
) -> list[int]:
    """Reorder `links` bottom-up in place and remap `occurrences[*].link_idx`."""
    num_links = len(links)
    if num_links == 0:
        return []
    ordered = bottom_up_link_order(num_links, occurrences)
    old_to_new = [0] * num_links
    for new_idx, old_idx in enumerate(ordered):
        old_to_new[old_idx] = new_idx
    reordered: list[LinkEntry] = []
    for new_idx, old_idx in enumerate(ordered):
        entry = links[old_idx]
        entry.index = new_idx + 1
        reordered.append(entry)
    links[:] = reordered
    for occ in occurrences:
        if 0 <= occ.link_idx < num_links:
            occ.link_idx = old_to_new[occ.link_idx]
    return old_to_new


# --- Palette & Cell Buffer Renderer ---

class _Palette:
    """26-color Catppuccin Mocha / Latte ANSI helper."""

    def __init__(self, mode: str = mux_theme.DARK) -> None:
        self.mode = mux_theme.normalize_mode(mode)
        self.rgb = mux_theme.get_palette(self.mode)
        self.fg = {k: mux_theme.ansi_fg(v) for k, v in self.rgb.items()}
        self.bg = {k: mux_theme.ansi_bg(v) for k, v in self.rgb.items()}
        self.bg['none'] = '\033[49m'

    def style(
        self,
        fg_name: str = 'text',
        bg_name: str = 'none',
        *,
        bold: bool = False,
        underline: bool = False,
    ) -> str:
        parts = ['\033[0m']
        if bold:
            parts.append('\033[1m')
        if underline:
            parts.append('\033[4m')
        if fg_name and fg_name in self.fg:
            parts.append(self.fg[fg_name])
        parts.append(self.bg.get(bg_name, '\033[49m'))
        return ''.join(parts)


class CellBuffer:
    """2D terminal cell grid with wide-character-safe in-place overwrite."""

    def __init__(self, width: int, height: int, default_style: str = '\033[0m\033[49m') -> None:
        self.width = max(0, width)
        self.height = max(0, height)
        self.default_style = default_style
        self.chars: list[list[str]] = [[' '] * self.width for _ in range(self.height)]
        self.styles: list[list[str]] = [[default_style] * self.width for _ in range(self.height)]
        self.widths: list[list[int]] = [[1] * self.width for _ in range(self.height)]
        self.skip: list[list[bool]] = [[False] * self.width for _ in range(self.height)]

    def clear_rect(self, x: int, y: int, w: int, h: int, style: str | None = None) -> None:
        st = self.default_style if style is None else style
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        for row in range(y0, y1):
            if x0 > 0 and self.widths[row][x0 - 1] > 1:
                self.chars[row][x0 - 1] = ' '
                self.widths[row][x0 - 1] = 1
            if x1 < self.width and self.skip[row][x1]:
                self.chars[row][x1] = ' '
                self.widths[row][x1] = 1
                self.skip[row][x1] = False
            for col in range(x0, x1):
                self.chars[row][col] = ' '
                self.styles[row][col] = st
                self.widths[row][col] = 1
                self.skip[row][col] = False

    def set_string(self, x: int, y: int, text: str, max_w: int, style: str) -> int:
        """Write `text` starting at `(x, y)` up to `max_w` columns; returns columns written."""
        if y < 0 or y >= self.height or x >= self.width or max_w <= 0:
            return 0
        x_end = min(self.width, x + max_w)
        if x > 0 and self.widths[y][x - 1] > 1:
            self.chars[y][x - 1] = ' '
            self.widths[y][x - 1] = 1
            self.skip[y][x] = False
        col = x
        for _s, _e, cluster, cw in iter_clusters(text):
            if cw <= 0:
                continue
            if col + cw > x_end:
                break
            if col >= 0:
                if self.widths[y][col] > 1 and col + 1 < self.width:
                    self.chars[y][col + 1] = ' '
                    self.widths[y][col + 1] = 1
                    self.skip[y][col + 1] = False
                if cw > 1 and col + 1 < self.width:
                    if self.widths[y][col + 1] > 1 and col + 2 < self.width:
                        self.chars[y][col + 2] = ' '
                        self.widths[y][col + 2] = 1
                        self.skip[y][col + 2] = False
                self.chars[y][col] = cluster
                self.styles[y][col] = style
                self.widths[y][col] = cw
                self.skip[y][col] = False
                for k in range(1, cw):
                    if col + k < self.width:
                        self.chars[y][col + k] = ''
                        self.styles[y][col + k] = style
                        self.widths[y][col + k] = 0
                        self.skip[y][col + k] = True
            col += cw
        return col - x

    def set_style_range(self, y: int, c_start: int, c_end: int, style: str) -> None:
        if y < 0 or y >= self.height:
            return
        x0 = max(0, c_start)
        x1 = min(self.width, c_end)
        for col in range(x0, x1):
            self.styles[y][col] = style

    def overwrite_ascii_cell_safely(self, x: int, y: int, ch: str, style: str) -> None:
        """Safely overwrite a single ASCII cell, clearing split 2-column glyph halves."""
        if x < 0 or x >= self.width or y < 0 or y >= self.height:
            return
        if x > 0 and self.widths[y][x - 1] > 1:
            self.chars[y][x - 1] = ' '
            self.widths[y][x - 1] = 1
            self.skip[y][x] = False
        if self.widths[y][x] > 1 and x + 1 < self.width:
            self.chars[y][x + 1] = ' '
            self.widths[y][x + 1] = 1
            self.skip[y][x + 1] = False
        self.chars[y][x] = ch
        self.styles[y][x] = style
        self.widths[y][x] = 1
        self.skip[y][x] = False

    def render_ansi(self) -> str:
        out: list[str] = ['\033[H']
        for y in range(self.height):
            if y > 0:
                out.append('\r\n')
            cur_style = ''
            row_chars = self.chars[y]
            row_styles = self.styles[y]
            row_skip = self.skip[y]
            for x in range(self.width):
                if row_skip[x]:
                    continue
                st = row_styles[x]
                if st != cur_style:
                    out.append(st)
                    cur_style = st
                out.append(row_chars[x])
        out.append('\033[0m')
        return ''.join(out)


# --- Filtering & Search Highlighting ---

def link_matches_query(entry: LinkEntry, query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return True
    badge_txt, _ = link_badge(entry)
    hay_label = entry.label.lower()
    hay_url = entry.url.lower()
    hay_badge = badge_txt.strip().lower()
    return all(
        (term in hay_label) or (term in hay_url) or (term in hay_badge)
        for term in q.split()
    )


def filter_link_indices(links: list[LinkEntry], query: str) -> list[int]:
    if not query.strip():
        return list(range(len(links)))
    return [idx for idx, entry in enumerate(links) if link_matches_query(entry, query)]


def _query_match_mask(text: str, query: str) -> list[bool]:
    q = query.strip()
    if not q or not text:
        return [False] * len(text)
    lower = text.lower()
    mask = [False] * len(text)
    for term in q.split():
        t = term.lower()
        if not t:
            continue
        pos = 0
        while True:
            found = lower.find(t, pos)
            if found < 0:
                break
            for k in range(found, min(found + len(t), len(mask))):
                mask[k] = True
            pos = found + len(t)
    return mask


def _highlight_ansi_text(text: str, query: str, base_sgr: str, pal: _Palette) -> str:
    mask = _query_match_mask(text, query)
    if not any(mask):
        return text
    hl_sgr = pal.style('crust', 'yellow', bold=True)
    out: list[str] = []
    in_hl = False
    for idx, ch in enumerate(text):
        if mask[idx] != in_hl:
            in_hl = mask[idx]
            out.append(hl_sgr if in_hl else base_sgr)
        out.append(ch)
    if in_hl:
        out.append(base_sgr)
    return ''.join(out)


# --- Interactive State Machine (`LinkPickerView`) ---

class LinkPickerView:
    """Interactive Vimium Hints + Searchable List Modal view state."""

    def __init__(self, state: LinkPickerState, *, can_relaunch_centered: bool = False) -> None:
        self.cwd = state.cwd
        self.host = state.host
        self.plain_lines = list(state.plain_lines)
        self.links = [
            LinkEntry(
                index=l.index, label=l.label, url=l.url, kind=l.kind,
                file_path=l.file_path, start_line=l.start_line, end_line=l.end_line,
            )
            for l in state.links
        ]
        self.occurrences = [
            PositionedLinkOccurrence(
                link_idx=o.link_idx, badge_row=o.badge_row, badge_col=o.badge_col,
                segments=[VisualLinkSegment(s.row, s.col_start, s.col_end) for s in o.segments],
            )
            for o in state.occurrences
        ]
        sort_links_bottom_up(self.links, self.occurrences)
        self.link_hints = generate_prefix_free_hints(len(self.links))
        self.hint_to_link = {code: idx for idx, code in enumerate(self.link_hints) if code}

        self.has_hints = bool(self.occurrences) and bool(self.hint_to_link)
        if state.initial_mode == 'list_search':
            self.mode = MODE_LIST
            self.searching = True
        elif state.initial_mode == MODE_LIST or not self.has_hints:
            self.mode = MODE_LIST
            self.searching = False
        else:
            self.mode = MODE_HINTS
            self.searching = False

        self.selected = 0
        self.query = ''
        self.query_cursor = 0
        self.action_mode = ACTION_OPEN
        self.typed_prefix = ''
        self.shift_held = False
        self.can_relaunch_centered = can_relaunch_centered
        self.viewport_size: tuple[int, int] = (
            max(80, max((display_width(l) for l in self.plain_lines), default=80)),
            max(24, len(self.plain_lines)),
        )
        self.should_quit = False
        self.result_action: dict[str, Any] | None = None

    @property
    def has_pending_hint_input(self) -> bool:
        return self.action_mode != ACTION_OPEN or bool(self.typed_prefix) or self.shift_held

    def clear_hint_input(self) -> None:
        self.action_mode = ACTION_OPEN
        self.typed_prefix = ''
        self.shift_held = False

    def clear_search(self) -> None:
        self.searching = False
        self.query = ''
        self.query_cursor = 0
        self.clear_hint_input()

    def start_search(self) -> None:
        self.clear_hint_input()
        self.searching = True
        self.query = ''
        self.query_cursor = 0

    def switch_to_list_mode(self, *, start_search: bool) -> None:
        self.clear_hint_input()
        w, h = self.viewport_size
        if self.can_relaunch_centered and is_viewport_too_small_for_modal(w, h):
            self.result_action = {
                'action': 'relaunch_centered',
                'mode': 'list_search' if start_search else MODE_LIST,
            }
            self.should_quit = True
            return
        self.mode = MODE_LIST
        if start_search:
            self.start_search()

    def _trigger_link(self, link_idx: int, *, new_window: bool) -> None:
        if not (0 <= link_idx < len(self.links)):
            self.clear_hint_input()
            self.should_quit = True
            return
        entry = self.links[link_idx]
        self.selected = link_idx
        act = self.action_mode
        self.clear_hint_input()

        if act == ACTION_COPY_URL:
            self.result_action = {
                'action': 'copy',
                'text': copy_text_for_entry(entry, prefer_resolved=False, cwd=self.cwd, host=self.host),
            }
            self.should_quit = True
            return
        if act == ACTION_COPY_RESOLVED:
            self.result_action = {
                'action': 'copy',
                'text': copy_text_for_entry(entry, prefer_resolved=True, cwd=self.cwd, host=self.host),
            }
            self.should_quit = True
            return
        if act == ACTION_OPEN_BROWSER:
            self.result_action = {
                'action': 'open_url',
                'url': entry.url,
            }
            self.should_quit = True
            return

        # Default Open
        if entry.kind == 'file':
            self.result_action = {
                'action': 'open_file',
                'path': entry.file_path or entry.label,
                'url': entry.url,
                'line': entry.start_line,
                'end_line': entry.end_line,
                'new_window': bool(new_window),
                'cwd': self.cwd,
            }
        else:
            self.result_action = {
                'action': 'open_url',
                'url': entry.url,
                'new_window': bool(new_window),
            }
        self.should_quit = True

    def _handle_hints_key(self, ev: str) -> None:
        if ev in ('ESC', 'CTRL_C'):
            self.should_quit = True
            return
        if ev == 'BS':
            if self.typed_prefix:
                self.typed_prefix = self.typed_prefix[:-1]
                if not self.typed_prefix:
                    self.shift_held = False
            elif self.action_mode != ACTION_OPEN:
                self.action_mode = ACTION_OPEN
            return
        if ev in ('TAB', 'SHIFT_TAB'):
            self.switch_to_list_mode(start_search=False)
            return
        if ev == 'CHAR:/':
            self.switch_to_list_mode(start_search=True)
            return
        if ev == 'CHAR:y' and not self.typed_prefix:
            self.shift_held = False
            self.action_mode = ACTION_OPEN if self.action_mode == ACTION_COPY_URL else ACTION_COPY_URL
            return
        if ev == 'CHAR:Y' and not self.typed_prefix:
            self.shift_held = False
            self.action_mode = ACTION_OPEN if self.action_mode == ACTION_COPY_RESOLVED else ACTION_COPY_RESOLVED
            return
        if ev == 'CHAR:w' and not self.typed_prefix:
            self.shift_held = False
            self.action_mode = ACTION_OPEN if self.action_mode == ACTION_OPEN_BROWSER else ACTION_OPEN_BROWSER
            return
        if ev.startswith('CHAR:') and len(ev) == 6:
            ch = ev[5]
            if ch.isascii() and ch.isalpha():
                low = ch.lower()
                if low not in _HINT_ALPHABET_SET:
                    return
                is_shifted = ch.isupper()
                cand = self.typed_prefix + low
                target_idx = self.hint_to_link.get(cand)
                if target_idx is not None:
                    self._trigger_link(target_idx, new_window=(self.shift_held or is_shifted))
                    return
                if any(code.startswith(cand) for code in self.link_hints):
                    self.typed_prefix = cand
                    if is_shifted:
                        self.shift_held = True

    def _handle_search_input_key(self, ev: str, filtered: list[int], pos: int) -> None:
        if ev == 'CTRL_C':
            self.should_quit = True
            return
        if ev == 'ESC':
            self.clear_search()
            return
        if ev in ('ENTER', 'SHIFT_ENTER'):
            self.searching = False
            new_filtered = filter_link_indices(self.links, self.query)
            if new_filtered:
                self.selected = new_filtered[pos] if pos < len(new_filtered) else new_filtered[0]
            return
        if ev in ('DOWN', 'CTRL_N'):
            if pos + 1 < len(filtered):
                self.selected = filtered[pos + 1]
            return
        if ev in ('UP', 'CTRL_P'):
            if pos > 0 and filtered:
                self.selected = filtered[pos - 1]
            return

        changed = False
        cur = max(0, min(self.query_cursor, len(self.query)))
        if ev == 'LEFT':
            cur = max(0, cur - 1)
        elif ev == 'RIGHT':
            cur = min(len(self.query), cur + 1)
        elif ev in ('HOME', 'CTRL_A'):
            cur = 0
        elif ev in ('END', 'CTRL_E'):
            cur = len(self.query)
        elif ev == 'BS':
            if cur > 0:
                self.query = self.query[:cur - 1] + self.query[cur:]
                cur -= 1
                changed = True
        elif ev == 'DEL':
            if cur < len(self.query):
                self.query = self.query[:cur] + self.query[cur + 1:]
                changed = True
        elif ev in ('CTRL_W', 'ALT_BS'):
            if cur > 0:
                left = self.query[:cur]
                k = len(left)
                while k > 0 and left[k - 1].isspace():
                    k -= 1
                while k > 0 and not left[k - 1].isspace():
                    k -= 1
                self.query = left[:k] + self.query[cur:]
                cur = k
                changed = True
        elif ev == 'CTRL_U':
            if cur > 0:
                self.query = self.query[cur:]
                cur = 0
                changed = True
        elif ev == 'CTRL_K':
            if cur < len(self.query):
                self.query = self.query[:cur]
                changed = True
        elif ev.startswith('CHAR:'):
            ch = ev[5:]
            if ch and ord(ch[0]) >= 0x20:
                self.query = self.query[:cur] + ch + self.query[cur:]
                cur += len(ch)
                changed = True

        self.query_cursor = cur
        if changed:
            new_filtered = filter_link_indices(self.links, self.query)
            if new_filtered:
                self.selected = new_filtered[0]

    def _handle_list_key(self, ev: str) -> None:
        filtered = filter_link_indices(self.links, self.query)
        try:
            pos = filtered.index(self.selected)
        except ValueError:
            pos = 0
        if filtered:
            self.selected = filtered[pos]

        if self.searching:
            self._handle_search_input_key(ev, filtered, pos)
            return

        if ev in ('TAB', 'SHIFT_TAB') and self.has_hints:
            self.clear_hint_input()
            self.mode = MODE_HINTS
            return
        if ev == 'CTRL_C':
            self.should_quit = True
            return
        if ev == 'ESC':
            if self.has_pending_hint_input:
                self.clear_hint_input()
            elif self.query:
                self.clear_search()
            else:
                self.should_quit = True
            return
        if ev == 'BS':
            if self.typed_prefix:
                self.typed_prefix = self.typed_prefix[:-1]
                if not self.typed_prefix:
                    self.shift_held = False
            elif self.action_mode != ACTION_OPEN:
                self.action_mode = ACTION_OPEN
            return
        if ev == 'CHAR:/':
            self.start_search()
            return
        if ev in ('DOWN', 'CTRL_N'):
            if pos + 1 < len(filtered):
                self.selected = filtered[pos + 1]
            return
        if ev in ('UP', 'CTRL_P'):
            if pos > 0 and filtered:
                self.selected = filtered[pos - 1]
            return
        if ev in ('PGDN', 'CTRL_D'):
            if filtered:
                self.selected = filtered[min(len(filtered) - 1, pos + 8)]
            return
        if ev in ('PGUP', 'CTRL_U'):
            if filtered:
                self.selected = filtered[max(0, pos - 8)]
            return
        if ev == 'HOME':
            if filtered:
                self.selected = filtered[0]
            return
        if ev == 'END':
            if filtered:
                self.selected = filtered[-1]
            return
        if ev in ('ENTER', 'SHIFT_ENTER'):
            if filtered:
                self._trigger_link(
                    filtered[pos],
                    new_window=(self.shift_held or ev == 'SHIFT_ENTER'),
                )
            else:
                self.clear_hint_input()
                self.should_quit = True
            return
        if ev == 'CHAR:y' and not self.typed_prefix:
            self.shift_held = False
            self.action_mode = ACTION_OPEN if self.action_mode == ACTION_COPY_URL else ACTION_COPY_URL
            return
        if ev == 'CHAR:Y' and not self.typed_prefix:
            self.shift_held = False
            self.action_mode = ACTION_OPEN if self.action_mode == ACTION_COPY_RESOLVED else ACTION_COPY_RESOLVED
            return
        if ev == 'CHAR:w' and not self.typed_prefix:
            self.shift_held = False
            self.action_mode = ACTION_OPEN if self.action_mode == ACTION_OPEN_BROWSER else ACTION_OPEN_BROWSER
            return
        if ev.startswith('CHAR:') and len(ev) == 6:
            ch = ev[5]
            if ch.isascii() and ch.isalpha():
                low = ch.lower()
                if low not in _HINT_ALPHABET_SET:
                    return
                is_shifted = ch.isupper()
                cand = self.typed_prefix + low
                for orig in filtered:
                    if orig < len(self.link_hints) and self.link_hints[orig] == cand:
                        self._trigger_link(orig, new_window=(self.shift_held or is_shifted))
                        return
                for orig in filtered:
                    if orig < len(self.link_hints) and self.link_hints[orig].startswith(cand):
                        self.typed_prefix = cand
                        if is_shifted:
                            self.shift_held = True
                        self.selected = orig
                        return

    def handle_key(self, ev: str) -> None:
        if self.mode == MODE_HINTS:
            self._handle_hints_key(ev)
        else:
            self._handle_list_key(ev)


# --- Layout & Rendering ---

def _hint_badge_col_width(hints: list[str]) -> tuple[int, int]:
    max_w = max((len(h) for h in hints), default=1)
    return (max_w, max_w + 3)


def _format_row_columns(
    entry: LinkEntry,
    prefix_cols: int,
    block_inner_w: int,
) -> tuple[str, int, str]:
    url_clean = entry.url.strip()
    url_nat_w = display_width(url_clean)
    is_redundant = (entry.kind == 'url') and (entry.label == shorten_url(url_clean))
    if is_redundant:
        label_max_w = 24
    else:
        avail = max(0, block_inner_w - (prefix_cols + 3))
        url_reserve = min(url_nat_w, 28)
        label_max_w = max(24, min(60, avail - url_reserve))
    label_trimmed = format_picker_label(entry.label, label_max_w)
    label_w = display_width(label_trimmed)
    url_max_w = max(8, block_inner_w - (prefix_cols + label_w + 3))
    url_trimmed = format_picker_url(url_clean, url_max_w)
    return (label_trimmed, label_w, url_trimmed)


def desired_picker_width(links: list[LinkEntry]) -> int:
    hints = generate_prefix_free_hints(len(links))
    _, badge_col_w = _hint_badge_col_width(hints)
    max_needed = 88
    for entry in links:
        badge_txt, _ = link_badge(entry)
        prefix_cols = 3 + badge_col_w + len(badge_txt) + 1
        is_redundant = (entry.kind == 'url') and (entry.label == shorten_url(entry.url))
        cap = 24 if is_redundant else 60
        label_trimmed = format_picker_label(entry.label, cap)
        label_w = display_width(label_trimmed)
        url_w = display_width(entry.url.strip())
        row_w = 2 + prefix_cols + label_w + 2 + url_w + 1
        max_needed = max(max_needed, row_w)
    return max(88, min(120, max_needed))


def _wrap_header_hint_items(inner_w: int, show_tab_toggle: bool) -> list[list[tuple[str, str]]]:
    items = _LIST_HINTS_WITH_TAB if show_tab_toggle else _LIST_HINTS
    max_w = max(20, inner_w)
    lines: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] = []
    cur_w = 1
    for k, desc in items:
        item_w = display_width(k) + 2 + display_width(desc)
        sep_w = 3 if cur else 0
        if cur and cur_w + sep_w + item_w > max_w:
            lines.append(cur)
            cur = []
            cur_w = 1
            sep_w = 0
        cur.append((k, desc))
        cur_w += sep_w + item_w
    if cur:
        lines.append(cur)
    return lines


def _list_modal_layout(
    width: int,
    height: int,
    desired_w: int,
    link_count: int,
    selected_pos: int,
    has_search_bar: bool,
    show_tab_toggle: bool,
) -> tuple[tuple[int, int, int, int], int, int, int]:
    """Return `((popup_x, popup_y, popup_w, popup_h), scroll_offset, max_visible, header_rows)`."""
    if width <= desired_w:
        pop_w = width
    else:
        pop_w = max(min(24, width), min(desired_w, width - 2))
    inner_w = max(0, pop_w - 2)
    hint_lines = len(_wrap_header_hint_items(inner_w, show_tab_toggle))
    header_rows = hint_lines + 1
    search_rows = 1 if has_search_bar else 0
    content_rows = max(1, link_count)
    desired_h = max(6, min(22, content_rows + header_rows + search_rows + 2))
    pop_h = min(desired_h, height)
    pop_x = max(0, (width - pop_w) // 2)
    pop_y = max(0, (height - pop_h) // 2)
    total_inner_h = max(0, pop_h - 2)
    eff_header_rows = header_rows if total_inner_h > header_rows + search_rows else 0
    max_visible = max(1, total_inner_h - eff_header_rows - search_rows)
    scroll_offset = max(0, selected_pos + 1 - max_visible) if selected_pos >= max_visible else 0
    return ((pop_x, pop_y, pop_w, pop_h), scroll_offset, max_visible, eff_header_rows)


def compute_badge_start_cols(
    view: LinkPickerView,
    width: int,
    height: int,
) -> list[int]:
    """Compute display start column for each occurrence's Vimium hint badge.

    Moves the badge immediately to the left of `occ.badge_col` into consecutive
    unoccupied whitespace cells (up to `len(code)` columns) so link text stays
    uncovered whenever there is room. Falls back to covering the start of the
    link when no free space exists to the left.
    """
    n = len(view.occurrences)
    starts = [0] * n
    if width <= 0 or height <= 0 or n == 0:
        return starts

    rows_to_occ: dict[int, list[int]] = {}
    segments_by_row: dict[int, list[tuple[int, int]]] = {}
    for occ_idx, occ in enumerate(view.occurrences):
        if 0 <= occ.badge_row < height:
            rows_to_occ.setdefault(occ.badge_row, []).append(occ_idx)
        for seg in occ.segments:
            if 0 <= seg.row < height:
                segments_by_row.setdefault(seg.row, []).append((seg.col_start, seg.col_end))

    for row, occ_indices in rows_to_occ.items():
        occupied = [False] * width
        if row < len(view.plain_lines):
            col = 0
            for _s, _e, cluster, cw in iter_clusters(view.plain_lines[row]):
                if cw <= 0:
                    continue
                if col + cw > width:
                    break
                if cluster.strip():
                    for k in range(col, col + cw):
                        occupied[k] = True
                col += cw
        for c_start, c_end in segments_by_row.get(row, ()):
            for k in range(max(0, c_start), min(width, c_end)):
                occupied[k] = True

        occ_indices.sort(key=lambda i: (view.occurrences[i].badge_col, i))
        for occ_idx in occ_indices:
            occ = view.occurrences[occ_idx]
            code = view.link_hints[occ.link_idx] if occ.link_idx < len(view.link_hints) else ''
            code_len = len(code) if code else 1
            if width < code_len:
                starts[occ_idx] = 0
                continue
            anchor = occ.badge_col
            shift = 0
            if 0 < anchor < width:
                while shift < code_len:
                    cand = anchor - 1 - shift
                    if cand < 0 or occupied[cand]:
                        break
                    shift += 1
            start_col = max(0, min(anchor - shift, width - code_len))
            starts[occ_idx] = start_col
            if code:
                for k in range(start_col, min(width, start_col + code_len)):
                    occupied[k] = True

    return starts


def _rect_overlaps_occurrences(
    row: int,
    col_start: int,
    col_end: int,
    view: LinkPickerView,
    badge_starts: list[int] | None = None,
) -> bool:
    for idx, occ in enumerate(view.occurrences):
        code_len = len(view.link_hints[occ.link_idx]) if occ.link_idx < len(view.link_hints) else 1
        if occ.badge_row == row:
            b_start = badge_starts[idx] if badge_starts is not None else occ.badge_col
            if b_start < col_end and (b_start + code_len) > col_start:
                return True
        for seg in occ.segments:
            if seg.row == row and seg.col_start < col_end and seg.col_end > col_start:
                return True
    return False


def _build_corner_hud_spans(
    view: LinkPickerView,
    max_width: int,
    pal: _Palette,
) -> tuple[list[tuple[str, str]], int] | None:
    if max_width < 18:
        return None
    pill_bg = 'surface0'
    sep = (' · ', pal.style('surface2', pill_bg))
    key_s = pal.style('yellow', pill_bg, bold=True)
    txt_s = pal.style('subtext0', pill_bg)

    if view.action_mode == ACTION_COPY_URL:
        accent = 'green'
        body = [
            (' COPY URL ', pal.style('crust', 'green', bold=True)),
            (' type hint ', txt_s),
            ('BS', key_s),
            (':back ', txt_s),
        ]
    elif view.action_mode == ACTION_COPY_RESOLVED:
        accent = 'peach'
        body = [
            (' COPY PATH ', pal.style('crust', 'peach', bold=True)),
            (' type hint ', txt_s),
            ('BS', key_s),
            (':back ', txt_s),
        ]
    elif view.action_mode == ACTION_OPEN_BROWSER:
        accent = 'sapphire'
        body = [
            (' BROWSER ', pal.style('crust', 'sapphire', bold=True)),
            (' type hint ', txt_s),
            ('BS', key_s),
            (':back ', txt_s),
        ]
    elif view.action_mode == ACTION_OPEN and view.shift_held:
        accent = 'yellow'
        body = [
            (' NEW WIN ', pal.style('crust', 'yellow', bold=True)),
            (' finish hint ', txt_s),
            ('BS', key_s),
            (':back ', txt_s),
        ]
    else:
        accent = pill_bg
        icon_span = (' 󰌹 ', pal.style('blue', pill_bg))
        full = [
            icon_span,
            ('Shift', key_s), (':win', txt_s), sep,
            ('y/Y', key_s), (':copy', txt_s), sep,
            ('w', key_s), (':web', txt_s), sep,
            ('Tab/╱', key_s), (':list ', txt_s),
        ]
        full_w = sum(display_width(t) for t, _ in full)
        if full_w + 2 <= max_width:
            body = full
        else:
            body = [
                icon_span,
                ('y', key_s), (':cp ', txt_s),
                ('w', key_s), (':web ', txt_s),
                ('Tab', key_s), (':list ', txt_s),
            ]

    spans = [('', pal.style(accent, 'none'))] + body + [('', pal.style(pill_bg, 'none'))]
    total_w = sum(display_width(t) for t, _ in spans)
    if total_w > max_width:
        return None
    return (spans, total_w)


def _render_backdrop(buf: CellBuffer, plain_lines: list[str], pal: _Palette) -> None:
    dim_style = pal.style('overlay0', 'none')
    for row in range(min(buf.height, len(plain_lines))):
        buf.set_string(0, row, plain_lines[row], buf.width, dim_style)


def _badge_bg_name(action_mode: str) -> str:
    if action_mode == ACTION_COPY_URL:
        return 'green'
    if action_mode == ACTION_COPY_RESOLVED:
        return 'peach'
    if action_mode == ACTION_OPEN_BROWSER:
        return 'sapphire'
    return 'yellow'


def render_hints_frame(view: LinkPickerView, width: int, height: int, pal: _Palette) -> str:
    view.viewport_size = (width, height)
    if width <= 0 or height <= 0:
        return ''
    buf = CellBuffer(width, height, pal.style('overlay0', 'none'))
    _render_backdrop(buf, view.plain_lines, pal)

    bg_name = _badge_bg_name(view.action_mode)
    active_badge_style = pal.style('crust', bg_name, bold=True)
    typed_badge_style = pal.style('overlay1', 'surface1')

    # 1. Color-code underlined link spans for hints matching typed_prefix.
    for occ in view.occurrences:
        if occ.link_idx >= len(view.link_hints):
            continue
        code = view.link_hints[occ.link_idx]
        if not code or not code.startswith(view.typed_prefix):
            continue
        entry = view.links[occ.link_idx]
        _, cat_color = link_badge(entry)
        span_style = pal.style(cat_color, 'none', underline=True)
        for seg in occ.segments:
            if 0 <= seg.row < height:
                buf.set_style_range(seg.row, seg.col_start, seg.col_end, span_style)

    badge_starts = compute_badge_start_cols(view, width, height)

    # 2. Place each matching link's Vimium hint badge (to the left of the link when space permits).
    for occ_idx, occ in enumerate(view.occurrences):
        if occ.link_idx >= len(view.link_hints):
            continue
        code = view.link_hints[occ.link_idx]
        if not code or not code.startswith(view.typed_prefix) or occ.badge_row >= height:
            continue
        code_len = len(code)
        if width < code_len:
            continue
        start_col = badge_starts[occ_idx]
        for idx, ch in enumerate(code):
            x = start_col + idx
            if idx < len(view.typed_prefix):
                buf.overwrite_ascii_cell_safely(x, occ.badge_row, ch, typed_badge_style)
            else:
                disp = ch.upper() if view.shift_held else ch
                buf.overwrite_ascii_cell_safely(x, occ.badge_row, disp, active_badge_style)

    # 3. Draw compact 1-line HUD pill in the first link-free corner.
    if height >= 2:
        hud = _build_corner_hud_spans(view, max(0, width - 2), pal)
        if hud is not None:
            spans, pill_w = hud
            right_col = max(0, width - pill_w - 1)
            bottom_row = height - 1
            left_col = min(1, max(0, width - pill_w))
            candidates = [
                (0, right_col),
                (bottom_row, right_col),
                (0, left_col),
                (bottom_row, left_col),
            ]
            chosen = next(
                (
                    (r, c)
                    for r, c in candidates
                    if not _rect_overlaps_occurrences(r, c, c + pill_w, view, badge_starts)
                ),
                None,
            )
            if chosen is not None:
                hr, hc = chosen
                buf.clear_rect(hc, hr, pill_w, 1, pal.style('subtext0', 'none'))
                cx = hc
                for text, st in spans:
                    cx += buf.set_string(cx, hr, text, max(0, hc + pill_w - cx), st)

    return '\033[?2026h\033[?25l' + buf.render_ansi() + '\033[?2026l'


def render_list_frame(view: LinkPickerView, width: int, height: int, pal: _Palette) -> str:
    view.viewport_size = (width, height)
    if width <= 0 or height <= 0:
        return ''
    buf = CellBuffer(width, height, pal.style('overlay0', 'none'))
    if view.plain_lines:
        _render_backdrop(buf, view.plain_lines, pal)

    links = view.links
    hints = view.link_hints
    max_hint_w, badge_col_w = _hint_badge_col_width(hints)
    filtered = filter_link_indices(links, view.query)
    try:
        selected_pos = filtered.index(view.selected)
    except ValueError:
        selected_pos = 0
    has_search_bar = view.searching or bool(view.query)
    desired_w = desired_picker_width(links)
    (pop_x, pop_y, pop_w, pop_h), scroll_offset, max_visible, header_rows = _list_modal_layout(
        width, height, desired_w, len(filtered), selected_pos, has_search_bar, view.has_hints
    )

    buf.clear_rect(pop_x, pop_y, pop_w, pop_h, pal.style('text', 'none'))
    border_style = pal.style('blue', 'none')
    title_style = pal.style('blue', 'none', bold=True)
    inner_w = max(0, pop_w - 2)
    q_trimmed = view.query.strip()

    # Title string
    total_filtered = len(filtered)
    if q_trimmed:
        if total_filtered > max_visible:
            s_num = scroll_offset + 1
            e_num = min(scroll_offset + max_visible, total_filtered)
            title_str = f' 󰌹 Open Link ({s_num}-{e_num} of {total_filtered}/{len(links)} links) '
        else:
            title_str = f' 󰌹 Open Link ({total_filtered}/{len(links)} links) '
    elif total_filtered > max_visible:
        s_num = scroll_offset + 1
        e_num = min(scroll_offset + max_visible, total_filtered)
        title_str = f' 󰌹 Open Link ({s_num}-{e_num} of {total_filtered} links) '
    else:
        title_str = f' 󰌹 Open Link ({len(links)} links) '

    # Top border + title
    if pop_w >= 2 and pop_h >= 2:
        buf.overwrite_ascii_cell_safely(pop_x, pop_y, '┌', border_style)
        buf.overwrite_ascii_cell_safely(pop_x + pop_w - 1, pop_y, '┐', border_style)
        title_fit = truncate_right(title_str, inner_w)
        tw = buf.set_string(pop_x + 1, pop_y, title_fit, inner_w, title_style)
        if inner_w > tw:
            buf.set_string(pop_x + 1 + tw, pop_y, '─' * (inner_w - tw), inner_w - tw, border_style)

        # Side borders + bottom border
        for ry in range(pop_y + 1, pop_y + pop_h - 1):
            buf.overwrite_ascii_cell_safely(pop_x, ry, '│', border_style)
            buf.overwrite_ascii_cell_safely(pop_x + pop_w - 1, ry, '│', border_style)
        bot_y = pop_y + pop_h - 1
        buf.overwrite_ascii_cell_safely(pop_x, bot_y, '└', border_style)
        buf.set_string(pop_x + 1, bot_y, '─' * inner_w, inner_w, border_style)
        buf.overwrite_ascii_cell_safely(pop_x + pop_w - 1, bot_y, '┘', border_style)

    cur_y = pop_y + 1
    inner_x = pop_x + 1

    # Header hint rows + separator rule
    if header_rows > 0:
        hint_slots = max(0, header_rows - 1)
        key_style = pal.style('yellow', 'none', bold=True)
        desc_style = pal.style('subtext0', 'none')
        sep_style = pal.style('surface2', 'none')
        if view.has_pending_hint_input:
            if view.action_mode == ACTION_COPY_URL:
                pill_lbl, pill_bg = ' COPY URL ', 'green'
            elif view.action_mode == ACTION_COPY_RESOLVED:
                pill_lbl, pill_bg = ' COPY PATH ', 'peach'
            elif view.action_mode == ACTION_OPEN_BROWSER:
                pill_lbl, pill_bg = ' BROWSER ', 'sapphire'
            elif view.shift_held:
                pill_lbl, pill_bg = ' NEW WIN ', 'yellow'
            else:
                pill_lbl, pill_bg = ' HINT ', 'yellow'
            cx = inner_x
            cx += buf.set_string(cx, cur_y, ' ', inner_w, desc_style)
            cx += buf.set_string(cx, cur_y, pill_lbl, max(0, inner_x + inner_w - cx), pal.style('crust', pill_bg, bold=True))
            if view.typed_prefix:
                shown = view.typed_prefix.upper() if view.shift_held else view.typed_prefix
                cx += buf.set_string(cx, cur_y, f' {shown}_', max(0, inner_x + inner_w - cx), key_style)
            if inner_w >= 54:
                tail_spans = [
                    (' type hint', desc_style), (' · ', sep_style),
                    ('Enter', key_style), (': selected', desc_style), (' · ', sep_style),
                    ('BS', key_style), (': back', desc_style),
                ]
            else:
                tail_spans = [
                    (' hint ', desc_style), ('Enter', key_style), (':sel ', desc_style),
                    ('BS', key_style), (':back', desc_style),
                ]
            for t, st in tail_spans:
                cx += buf.set_string(cx, cur_y, t, max(0, inner_x + inner_w - cx), st)
            cur_y += hint_slots
        else:
            wrapped = _wrap_header_hint_items(inner_w, view.has_hints)
            for row_items in wrapped[:hint_slots]:
                cx = inner_x
                cx += buf.set_string(cx, cur_y, ' ', inner_w, desc_style)
                for idx_i, (k, desc) in enumerate(row_items):
                    if idx_i > 0:
                        cx += buf.set_string(cx, cur_y, ' · ', max(0, inner_x + inner_w - cx), sep_style)
                    cx += buf.set_string(cx, cur_y, k, max(0, inner_x + inner_w - cx), key_style)
                    cx += buf.set_string(cx, cur_y, f': {desc}', max(0, inner_x + inner_w - cx), desc_style)
                cur_y += 1
        buf.set_string(inner_x, cur_y, '─' * inner_w, inner_w, pal.style('surface1', 'none'))
        cur_y += 1

    # Link rows + post-frame OSC 8 overlays
    badge_bg = _badge_bg_name(view.action_mode)
    active_badge_style = pal.style('crust', badge_bg, bold=True)
    typed_badge_style = pal.style('overlay1', 'surface1')
    dimmed_badge_style = pal.style('overlay0', 'surface0')
    osc8_overlays: list[str] = []

    max_row_y = pop_y + pop_h - 1 - (1 if has_search_bar else 0)
    if not filtered:
        if cur_y < max_row_y:
            buf.set_string(
                inner_x, cur_y, f'   No links matching "{q_trimmed}"',
                inner_w, pal.style('overlay0', 'none'),
            )
    else:
        for vis_i, orig_idx in enumerate(filtered[scroll_offset:scroll_offset + max_visible]):
            ry = cur_y + vis_i
            if ry >= max_row_y:
                break
            pos = scroll_offset + vis_i
            entry = links[orig_idx]
            is_sel = (pos == selected_pos)
            row_bg = 'surface0' if is_sel else 'none'
            row_fill_style = pal.style('text', row_bg)
            buf.clear_rect(inner_x, ry, inner_w, 1, row_fill_style)

            badge_txt, badge_color = link_badge(entry)
            code = hints[orig_idx] if orig_idx < len(hints) else ''
            matches_prefix = (not view.typed_prefix) or code.startswith(view.typed_prefix)
            pad_spaces = ' ' * (max(0, max_hint_w - len(code)) + 1)
            prefix_cols = 3 + badge_col_w + len(badge_txt) + 1
            label_trimmed, label_w, url_trimmed = _format_row_columns(entry, prefix_cols, inner_w)

            cx = inner_x
            marker = ' ▶ ' if is_sel else '   '
            cx += buf.set_string(
                cx, ry, marker, max(0, inner_x + inner_w - cx),
                pal.style('blue' if matches_prefix else 'overlay0', row_bg, bold=True),
            )
            if not matches_prefix:
                cx += buf.set_string(cx, ry, f' {code} ', max(0, inner_x + inner_w - cx), dimmed_badge_style)
            elif not view.typed_prefix:
                disp = code.upper() if view.shift_held else code
                cx += buf.set_string(cx, ry, f' {disp} ', max(0, inner_x + inner_w - cx), active_badge_style)
            else:
                t_len = min(len(view.typed_prefix), len(code))
                t_part = code[:t_len]
                r_part = code[t_len:].upper() if view.shift_held else code[t_len:]
                cx += buf.set_string(cx, ry, f' {t_part}', max(0, inner_x + inner_w - cx), typed_badge_style)
                cx += buf.set_string(cx, ry, f'{r_part} ', max(0, inner_x + inner_w - cx), active_badge_style)

            cx += buf.set_string(cx, ry, pad_spaces, max(0, inner_x + inner_w - cx), row_fill_style)
            if matches_prefix:
                cx += buf.set_string(
                    cx, ry, badge_txt, max(0, inner_x + inner_w - cx),
                    pal.style('mantle', badge_color, bold=True),
                )
            else:
                cx += buf.set_string(cx, ry, badge_txt, max(0, inner_x + inner_w - cx), dimmed_badge_style)
            cx += buf.set_string(cx, ry, ' ', max(0, inner_x + inner_w - cx), row_fill_style)

            label_x = cx
            if matches_prefix:
                lbl_s = pal.style('text', row_bg, bold=True)
                url_s = pal.style('sapphire', row_bg, underline=True)
            else:
                lbl_s = pal.style('overlay0', row_bg)
                url_s = pal.style('overlay0', row_bg)

            cx += buf.set_string(cx, ry, label_trimmed, max(0, inner_x + inner_w - cx), lbl_s)
            cx += buf.set_string(cx, ry, '  ', max(0, inner_x + inner_w - cx), row_fill_style)
            url_x = cx
            buf.set_string(cx, ry, url_trimmed, max(0, inner_x + inner_w - cx), url_s)

            # Build clickable OSC 8 overlay (with search highlighting) clamped inside modal border.
            lbl_vis = truncate_right(label_trimmed, max(0, inner_x + inner_w - label_x), ellipsis='')
            url_vis = truncate_right(url_trimmed, max(0, inner_x + inner_w - url_x), ellipsis='')
            if matches_prefix and q_trimmed:
                lbl_ansi = _highlight_ansi_text(lbl_vis, q_trimmed, lbl_s, pal)
                url_ansi = _highlight_ansi_text(url_vis, q_trimmed, url_s, pal)
            else:
                lbl_ansi = lbl_vis
                url_ansi = url_vis
            if label_x < inner_x + inner_w and lbl_vis:
                osc8_overlays.append(
                    f'\033[{ry + 1};{label_x + 1}H{lbl_s}{format_osc8(entry.url, lbl_ansi)}\033[0m'
                )
            if url_x < inner_x + inner_w and url_vis:
                osc8_overlays.append(
                    f'\033[{ry + 1};{url_x + 1}H{url_s}{format_osc8(entry.url, url_ansi)}\033[0m'
                )

    # Bottom search bar
    cursor_pos: tuple[int, int] | None = None
    if has_search_bar and pop_h >= 3 and inner_w > 0:
        bar_y = pop_y + pop_h - 2
        buf.clear_rect(inner_x, bar_y, inner_w, 1, pal.style('text', 'none'))
        cx = inner_x
        cx += buf.set_string(cx, bar_y, ' / ', inner_w, pal.style('yellow', 'none', bold=True))

        suffix_parts: list[tuple[str, str]] = []
        if q_trimmed:
            if not filtered:
                suffix_parts.append(('  (no matches)', pal.style('red', 'none')))
            else:
                suffix_parts.append((f'  ({len(filtered)}/{len(links)} matches)', pal.style('subtext0', 'none')))
        if view.searching:
            suffix_parts.append(('  (Enter: confirm · Esc: clear)', pal.style('overlay0', 'none')))
        else:
            suffix_parts.append(('  (↑/↓: move · /: edit · Esc: clear)', pal.style('overlay0', 'none')))

        suffix_w = sum(display_width(t) for t, _ in suffix_parts)
        q_budget = max(8, inner_w - 3 - min(suffix_w, max(0, inner_w - 14)))
        q_text = view.query
        cur_idx = max(0, min(view.query_cursor, len(q_text)))
        # Window query horizontally around cursor if longer than budget
        if display_width(q_text) > q_budget:
            start_i = cur_idx
            used = 0
            while start_i > 0:
                cw = tui_term.char_width(q_text[start_i - 1])
                if used + cw >= max(1, q_budget - 2):
                    break
                used += cw
                start_i -= 1
            visible_q = truncate_right(q_text[start_i:], q_budget, ellipsis='')
            cursor_col_off = display_width(q_text[start_i:cur_idx])
        else:
            visible_q = q_text
            cursor_col_off = display_width(q_text[:cur_idx])

        q_start_x = cx
        cx += buf.set_string(cx, bar_y, visible_q, max(0, inner_x + inner_w - cx), pal.style('text', 'none'))
        for stxt, sst in suffix_parts:
            rem = max(0, inner_x + inner_w - cx)
            if rem <= 0:
                break
            cx += buf.set_string(cx, bar_y, stxt, rem, sst)
        if view.searching:
            cursor_x = min(inner_x + inner_w - 1, q_start_x + cursor_col_off)
            cursor_pos = (cursor_x, bar_y)

    parts = ['\033[?2026h\033[?25l', buf.render_ansi()]
    parts.extend(osc8_overlays)
    if cursor_pos is not None:
        parts.append(f'\033[{cursor_pos[1] + 1};{cursor_pos[0] + 1}H\033[?25h')
    else:
        parts.append('\033[?25l')
    parts.append('\033[?2026l')
    return ''.join(parts)


def render_frame(view: LinkPickerView, width: int, height: int, pal: _Palette) -> str:
    if view.mode == MODE_HINTS:
        return render_hints_frame(view, width, height, pal)
    return render_list_frame(view, width, height, pal)


# --- Clipboard, Standalone Fallbacks & Action File ---

def copy_to_clipboard(text: str) -> bool:
    if not text:
        return False
    cmds: list[list[str]] = []
    if sys.platform == 'darwin' and shutil.which('pbcopy'):
        cmds.append(['pbcopy'])
    else:
        if os.environ.get('WAYLAND_DISPLAY') and shutil.which('wl-copy'):
            cmds.append(['wl-copy'])
        if shutil.which('xclip'):
            cmds.append(['xclip', '-selection', 'clipboard'])
        if shutil.which('xsel'):
            cmds.append(['xsel', '--clipboard', '--input'])
    for cmd in cmds:
        with suppress(Exception):
            res = subprocess.run(cmd, input=text.encode('utf-8'), check=False, timeout=2.0)
            if res.returncode == 0:
                return True
    with suppress(Exception):
        b64 = base64.b64encode(text.encode('utf-8')).decode('ascii')
        os.write(sys.stdout.fileno(), f'\033]52;c;{b64}\007'.encode('ascii'))
        return True
    return False


def _write_action_file(action_file: str, payload: dict[str, Any]) -> bool:
    if not action_file:
        return False
    try:
        tmp = f'{action_file}.tmp.{os.getpid()}'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(payload, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, action_file)
        return True
    except OSError:
        return False


def _execute_standalone_action(action: dict[str, Any]) -> None:
    kind = action.get('action')
    if kind == 'copy':
        copy_to_clipboard(str(action.get('text') or ''))
        return
    if kind == 'open_url':
        url = str(action.get('url') or '').strip()
        if not url:
            return
        if sys.platform == 'darwin' and shutil.which('open'):
            subprocess.Popen(
                ['open', url],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        elif shutil.which('xdg-open'):
            subprocess.Popen(
                ['xdg-open', url],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        return
    if kind == 'open_file':
        path = resolve_file_path_against_cwd(str(action.get('path') or ''), str(action.get('cwd') or ''))
        if not path:
            return
        path = os.path.expanduser(path)
        ed = shutil.which('nvim') or os.environ.get('EDITOR') or shutil.which('vim') or 'vi'
        cmd = [ed]
        line = action.get('line')
        if isinstance(line, int) and line > 0:
            cmd.append(f'+{line}')
        cmd.append(path)
        with suppress(Exception):
            subprocess.run(cmd, check=False)


# --- Main Interactive Loop ---

def _term_size() -> tuple[int, int]:
    try:
        sz = os.get_terminal_size(sys.stdout.fileno())
        if sz.columns > 0 and sz.lines > 0:
            return (sz.columns, sz.lines)
    except OSError:
        pass
    return (80, 24)


def run_link_picker(
    state: LinkPickerState,
    *,
    action_file: str = '',
    can_relaunch_centered: bool = False,
) -> dict[str, Any] | None:
    if not state.links:
        return None
    view = LinkPickerView(state, can_relaunch_centered=can_relaunch_centered)
    if not sys.stdin.isatty():
        return None

    theme_cache: list[Any] = []
    mode, _ = mux_theme.read_theme_mode_cached(theme_cache)
    pal = _Palette(mode)

    wake = tui_term.WakePipe()
    stop_flag = False
    need_redraw = True

    def _on_winch(_s: int, _f: Any) -> None:
        nonlocal need_redraw
        need_redraw = True
        wake.wake()

    def _on_usr1(_s: int, _f: Any) -> None:
        nonlocal need_redraw
        need_redraw = True
        wake.wake()

    def _on_term(_s: int, _f: Any) -> None:
        nonlocal stop_flag
        stop_flag = True
        wake.wake()

    prev_sigs = tui_term.install_panel_signals(on_winch=_on_winch, on_usr1=_on_usr1, on_term=_on_term)
    decoder = tui_term.IncrementalKeyDecoder()
    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()

    try:
        with tui_term.RawTerminal(fd=stdin_fd, alt_screen=True, mouse=False):
            while not stop_flag and not view.should_quit:
                new_mode, changed = mux_theme.read_theme_mode_cached(theme_cache)
                if changed:
                    pal = _Palette(new_mode)
                    need_redraw = True
                if need_redraw:
                    cols, rows = _term_size()
                    frame = render_frame(view, cols, rows, pal)
                    if frame:
                        with suppress(OSError):
                            os.write(stdout_fd, frame.encode('utf-8', errors='replace'))
                    need_redraw = False

                events, woke = tui_term.read_key_events(
                    stdin_fd, decoder, wake_fd=wake.r_fd, timeout=0.5,
                )
                if woke:
                    wake.drain()
                for ev in events:
                    if ev == 'EOF':
                        stop_flag = True
                        break
                    view.handle_key(ev)
                    need_redraw = True
                    if view.should_quit:
                        break
    finally:
        tui_term.restore_panel_signals(prev_sigs)
        wake.close()

    action = view.result_action
    if action is None:
        return None

    if action.get('action') == 'copy':
        copy_to_clipboard(str(action.get('text') or ''))
        if action_file:
            _write_action_file(action_file, action)
        return action

    if action_file:
        _write_action_file(action_file, action)
    else:
        _execute_standalone_action(action)
    return action


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Vimium-style terminal link picker overlay')
    parser.add_argument('capture_file', nargs='?', default='', help='ANSI+OSC8 screen capture file')
    parser.add_argument('--state-file', default='', help='Pre-serialized LinkPickerState JSON file')
    parser.add_argument('--action-file', default='', help='Output JSON action handoff file')
    parser.add_argument('--cwd', default='', help='Source pane working directory')
    parser.add_argument('--host', default='local', help='Source pane host')
    parser.add_argument('--mode', default='', choices=('', 'hints', 'list', 'list_search'))
    parser.add_argument('--cols', type=int, default=0, help='Source pane column width')
    parser.add_argument('--wrap-markers', action='store_true', help='Input uses Kitty wrap markers')
    parser.add_argument('--can-relaunch-centered', action='store_true', help='Allow centered modal relaunch')
    ns = parser.parse_args(argv)

    state: LinkPickerState | None = None
    if ns.state_file:
        try:
            with open(ns.state_file, encoding='utf-8') as f:
                state = LinkPickerState.from_dict(json.load(f))
        except Exception:
            return 1
        if ns.mode:
            state.initial_mode = ns.mode
    else:
        raw_text = ''
        if ns.capture_file:
            try:
                with open(ns.capture_file, encoding='utf-8', errors='replace') as f:
                    raw_text = f.read()
            except OSError:
                return 1
        elif not sys.stdin.isatty():
            raw_text = sys.stdin.read()
        if not raw_text:
            return 0
        eff_cwd = ns.cwd or os.getcwd()
        plain_lines, links, occurrences = extract_positioned_links(
            raw_text,
            pane_width=(ns.cols if ns.cols > 0 else None),
            wrap_markers=bool(ns.wrap_markers),
            cwd=eff_cwd,
        )
        if not links:
            return 0
        init_mode = ns.mode or (MODE_HINTS if occurrences else MODE_LIST)
        state = LinkPickerState(
            cwd=eff_cwd,
            host=ns.host or 'local',
            plain_lines=plain_lines,
            links=links,
            occurrences=occurrences,
            initial_mode=init_mode,
        )

    run_link_picker(
        state,
        action_file=ns.action_file,
        can_relaunch_centered=bool(ns.can_relaunch_centered),
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

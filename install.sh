#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
KITTY_DIR="$(dirname -- "${SCRIPT_DIR}")"
BIN_DIR="${HOME}/.local/bin"
CREATE_SP_ALIAS=0

for arg in "$@"; do
  case "${arg}" in
    --sp-alias) CREATE_SP_ALIAS=1 ;;
    -h|--help)
      echo "Usage: $0 [--sp-alias]"
      echo "  --sp-alias   Also symlink ~/.local/bin/sp -> kmux"
      exit 0
      ;;
  esac
done

mkdir -p "${BIN_DIR}"
chmod +x \
  "${SCRIPT_DIR}/kmux.py" \
  "${SCRIPT_DIR}/ssh.py" \
  "${SCRIPT_DIR}/mux_attach.py" \
  "${SCRIPT_DIR}/mux_bridge.py" \
  "${SCRIPT_DIR}/reattach.py" \
  "${SCRIPT_DIR}/hotkeys_panel.py" \
  "${SCRIPT_DIR}/hooks/kitty_agent_hook.py"

ln -sf "${SCRIPT_DIR}/kmux.py" "${BIN_DIR}/kmux"
echo "Installed kmux -> ${BIN_DIR}/kmux"

if [[ "${CREATE_SP_ALIAS}" -eq 1 ]]; then
  ln -sf "${SCRIPT_DIR}/kmux.py" "${BIN_DIR}/sp"
  echo "Installed sp alias -> ${BIN_DIR}/sp"
fi

# Install thin tab_bar.py shim if none exists at ~/.config/kitty/tab_bar.py
TAB_BAR_SHIM="${KITTY_DIR}/tab_bar.py"
if [[ ! -e "${TAB_BAR_SHIM}" ]]; then
  cat > "${TAB_BAR_SHIM}" <<'EOF'
"""Kitty custom tab bar entrypoint delegating to kitty_mux."""
import sys
from kitty.constants import config_dir

if config_dir not in sys.path:
    sys.path.insert(0, config_dir)

from kitty_mux.tab_bar import draw_tab  # noqa: F401
EOF
  echo "Created tab bar shim -> ${TAB_BAR_SHIM}"
else
  echo "Skipped ${TAB_BAR_SHIM} (already exists)"
fi

echo ""
echo "Next steps:"
echo "  1. Ensure ${BIN_DIR} is in your PATH."
echo "  2. Add kitty_mux watcher, tab_bar_style custom, and keybindings to ~/.config/kitty/kitty.conf (see README.md)."
echo "  3. Source shell integration from ${SCRIPT_DIR}/shell/kitty_mux.{fish,bash,zsh}."
echo "  4. Optional: configure ~/.config/kitty/kitty_mux.toml and drop plugins into ~/.config/kitty/kitty_mux.d/."

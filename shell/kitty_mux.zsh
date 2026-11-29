# kitty-mux shell integration for interactive zsh shells
# Source from ~/.zshrc:
#   [[ -r ~/.config/kitty/kitty_mux/shell/kitty_mux.zsh ]] && source ~/.config/kitty/kitty_mux/shell/kitty_mux.zsh

[[ -o interactive ]] || return 0

__kitty_tty="$(tty 2>/dev/null || true)"
if [[ "$__kitty_tty" == /dev/* ]]; then
  export KITTY_TTY="$__kitty_tty"
fi
unset __kitty_tty

typeset -g __kitty_remote_os=""
if [[ -r /etc/os-release ]]; then
  __kitty_remote_os="$(awk -F= '/^ID=/{gsub(/["'\'']/, "", $2); print tolower($2); exit}' /etc/os-release 2>/dev/null)"
fi
if [[ -z "$__kitty_remote_os" ]]; then
  __kitty_remote_os="$(uname -s 2>/dev/null | tr '[:upper:]' '[:lower:]')"
fi

__kitty_set_user_var() {
  local key="$1"
  local val="$2"
  local b64
  b64="$(printf '%s' "$val" | base64 | tr -d '\r\n')"
  printf '\033]1337;SetUserVar=%s=%s\033\\' "$key" "$b64"
}

__kitty_report_osc7() {
  local host
  host="$(hostname -f 2>/dev/null || hostname)"
  printf '\033]7;file://%s%s\033\\' "$host" "$PWD"
}

__kitty_report_mux_context() {
  __kitty_report_osc7
  __kitty_set_user_var remote_cwd "$PWD"
  if [[ -n "$__kitty_remote_os" ]]; then
    __kitty_set_user_var remote_os "$__kitty_remote_os"
  fi
  if [[ -n "${SHPOOL_SESSION_NAME:-}" ]]; then
    local host_alias="${KITTY_SSH_HOST:-$(hostname -s)}"
    __kitty_set_user_var shpool_host "$host_alias"
    __kitty_set_user_var shpool_session "$SHPOOL_SESSION_NAME"
  fi
}

__kitty_preexec() {
  if [[ -z "${TMUX_PANE:-}" ]]; then
    if [[ "$1" =~ '^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]+[[:space:]]+)*(.*/)?(agy|antigravity-cli)([[:space:]]|$)' ]]; then
      __kitty_set_user_var agent_status "idle"
    fi
  fi
}

__kitty_precmd() {
  __kitty_report_mux_context
  if [[ -z "${TMUX_PANE:-}" ]]; then
    __kitty_set_user_var agent_status ""
  fi
}

__kitty_chpwd() {
  __kitty_report_mux_context
}

kitty-notify() {
  local title="${1:-Notification}"
  local body="${2:-}"
  local nid="remote-$(date +%s)"
  if [[ -n "$body" ]]; then
    printf '\033]99;i=%s:d=0:p=title;%s\033\\\033]99;i=%s:d=1:p=body;%s\033\\' "$nid" "$title" "$nid" "$body"
  else
    printf '\033]99;i=%s:d=1:p=title;%s\033\\' "$nid" "$title"
  fi
}

kitty-open-url() {
  [[ -n "${1:-}" ]] && __kitty_set_user_var open_url "$1"
}

alias spls='shpool list'
alias spkill='shpool kill'
alias spdetach='shpool detach'

autoload -Uz add-zsh-hook
add-zsh-hook preexec __kitty_preexec
add-zsh-hook precmd __kitty_precmd
add-zsh-hook chpwd __kitty_chpwd

__kitty_report_mux_context

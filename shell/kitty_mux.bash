# kitty-mux shell integration for interactive bash shells
# Source from ~/.bashrc:
#   [ -r ~/.config/kitty/kitty_mux/shell/kitty_mux.bash ] && source ~/.config/kitty/kitty_mux/shell/kitty_mux.bash

case "$-" in
  *i*) ;;
  *) return 0 2>/dev/null || exit 0 ;;
esac

__kitty_tty="$(tty 2>/dev/null || true)"
case "$__kitty_tty" in
  /dev/*) export KITTY_TTY="$__kitty_tty" ;;
esac
unset __kitty_tty

__kitty_set_user_var() {
  local key="$1"
  local val="$2"
  local b64
  b64="$(printf '%s' "$val" | base64 | tr -d '\r\n')"
  printf '\033]1337;SetUserVar=%s=%s\033\\' "$key" "$b64"
}

__kitty_hostname="$(hostname -f 2>/dev/null || hostname)"

__kitty_report_osc7() {
  printf '\033]7;file://%s%s\033\\' "$__kitty_hostname" "$PWD"
}

__kitty_prompt_hook() {
  __kitty_report_osc7
}

kitty-notify() {
  local title="${1:-Notification}"
  local body="${2:-}"
  local nid="remote-$(date +%s)"
  if [ -n "$body" ]; then
    printf '\033]99;i=%s:d=0:p=title;%s\033\\\033]99;i=%s:d=1:p=body;%s\033\\' "$nid" "$title" "$nid" "$body"
  else
    printf '\033]99;i=%s:d=1:p=title;%s\033\\' "$nid" "$title"
  fi
}

kitty-open-url() {
  [ -n "${1:-}" ] && __kitty_set_user_var open_url "$1"
}

alias spls='zmx list'
alias spkill='zmx kill'
alias spdetach='zmx detach'

case ";${PROMPT_COMMAND:-};" in
  *";__kitty_prompt_hook;"*) ;;
  *)
    if [ -n "${PROMPT_COMMAND:-}" ]; then
      PROMPT_COMMAND="__kitty_prompt_hook;${PROMPT_COMMAND}"
    else
      PROMPT_COMMAND="__kitty_prompt_hook"
    fi
    ;;
esac

__kitty_report_osc7

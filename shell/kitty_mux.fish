# kitty-mux shell integration for interactive fish shells
if status is-interactive
    # Export controlling PTY so detached agent hooks (e.g. agy) always reach Kitty
    set -l __ktty (tty 2>/dev/null)
    if string match -q '/dev/*' -- "$__ktty"
        set -gx KITTY_TTY "$__ktty"
    end

    # Detect OS ID once (e.g. ubuntu, arch, darwin) for Kitty's statusbar host icon
    set -g __kitty_remote_os ""
    if test -r /etc/os-release
        set -g __kitty_remote_os (awk -F= '/^ID=/{gsub(/["'"'"']/, "", $2); print tolower($2); exit}' /etc/os-release 2>/dev/null)
    end
    if test -z "$__kitty_remote_os"
        set -g __kitty_remote_os (uname -s 2>/dev/null | tr '[:upper:]' '[:lower:]')
    end

    function __kitty_set_user_var --argument-names key val
        set -l b64 (printf '%s' "$val" | base64 | tr -d '\r\n')
        printf '\e]1337;SetUserVar=%s=%s\e\\' "$key" "$b64"
    end

    function __kitty_report_osc7
        set -l host (hostname -f 2>/dev/null; or hostname)
        set -l encoded (string escape --style=url -- "$PWD" | string replace -a '%2F' '/')
        printf '\e]7;file://%s%s\e\\' "$host" "$encoded"
    end

    function __kitty_report_mux_context
        __kitty_report_osc7
        __kitty_set_user_var remote_cwd "$PWD"
        if test -n "$__kitty_remote_os"
            __kitty_set_user_var remote_os "$__kitty_remote_os"
        end
        if set -q SHPOOL_SESSION_NAME; and test -n "$SHPOOL_SESSION_NAME"
            set -l host_alias "$KITTY_SSH_HOST"
            if test -z "$host_alias"
                set host_alias (hostname -s)
            end
            __kitty_set_user_var shpool_host "$host_alias"
            __kitty_set_user_var shpool_session "$SHPOOL_SESSION_NAME"
        end
    end

    function __kitty_on_preexec --on-event fish_preexec
        if not set -q TMUX_PANE; or test -z "$TMUX_PANE"
            if string match -rq '^\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:.*/)?(agy|antigravity-cli)(?:\s|$)' -- "$argv[1]"
                __kitty_set_user_var agent_status "idle"
            end
        end
    end

    function __kitty_on_prompt --on-event fish_prompt
        __kitty_report_mux_context
        if not set -q TMUX_PANE; or test -z "$TMUX_PANE"
            __kitty_set_user_var agent_status ""
        end
    end

    function __kitty_on_pwd --on-variable PWD
        __kitty_report_mux_context
    end

    # Convenience helper: emit an OSC 99 notification directly to Kitty
    function kitty-notify --argument-names title body
        test -z "$title"; and set title "Notification"
        set -l nid "remote-"(date +%s)
        if test -n "$body"
            printf '\e]99;i=%s:d=0:p=title;%s\e\\\e]99;i=%s:d=1:p=body;%s\e\\' "$nid" "$title" "$nid" "$body"
        else
            printf '\e]99;i=%s:d=1:p=title;%s\e\\' "$nid" "$title"
        end
    end

    # Convenience helper: open an HTTP(S) URL in the local browser from a remote shell
    function kitty-open-url --argument-names url
        if test -n "$url"
            __kitty_set_user_var open_url "$url"
        end
    end

    # Quick shpool session aliases
    alias spls='shpool list'
    alias spkill='shpool kill'
    alias spdetach='shpool detach'

    # Report context immediately on shell startup
    __kitty_report_mux_context
end

# Make remote kitten binary available when installed by kitten ssh
if test -d "$HOME/.local/share/kitty-ssh-kitten/kitty/bin"
    fish_add_path -a "$HOME/.local/share/kitty-ssh-kitten/kitty/bin"
end

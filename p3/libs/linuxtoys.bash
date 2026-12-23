# Reject unsupported hosts before loading helpers or touching session state.
python3 "$SCRIPT_DIR/app/architecture_cli.py" label host >/dev/null || return 1

# Shared read-only architecture preflight. Every refusal exits before a caller
# can authenticate, alter repositories, or replace an existing installation.
# Dialog lines come from libs/lang/<code>.lib; the inline floors keep the
# refusal legible when a language file predates these keys (synced scripts can
# run against an older installed app tree).
_architecture_check() {
    : "${arch_preflight_refused:=Refusing operation: architecture/availability preflight failed}"
    python3 "$SCRIPT_DIR/app/architecture_cli.py" "$@" || die "$arch_preflight_refused"
}

# Package-file preflight with a consent route for foreign-platform binaries.
# The plain `files` preflight refuses any payload embedding Windows/macOS
# binaries; those are inert data on Linux (multi-platform .node prebuilds,
# bundled VM guest assets), so after explicit user consent the same payload
# is re-validated under the `guest` content kind — which still requires
# native package metadata and host-ISA code evidence. The guest declaration
# is probed silently first: the consent prompt is only offered when it
# actually unlocks the payload. Every other refusal stays fatal, and callers
# that declare the guest kind themselves (pkg_fromfile --guest) never reach
# the consent path. When the consent route is taken, ARCH_PREFLIGHT_GUEST is
# set to 1 so a caller dispatching the same files to a nested preflight
# (pkg_fromurl handing a consented tarball to pkg_tarball) threads the
# declaration instead of asking again.
ARCH_PREFLIGHT_GUEST=0
_architecture_check_package_files() {
    local _native_output _output _status _detail
    ARCH_PREFLIGHT_GUEST=0
    _native_output=$(python3 "$SCRIPT_DIR/app/architecture_cli.py" files "$@" 2>&1)
    _status=$?
    if (( _status == 0 )); then
        return 0
    fi
    if [[ "$_native_output" != *"Non-Linux binary in payload"* ]]; then
        printf '%s\n' "$_native_output" >&2
        die "$arch_preflight_refused"
    fi
    # A consent prompt must actually unlock the payload: probe the guest
    # declaration silently first, and keep the plain refusal when even the
    # declared guest contract cannot accept it.
    _output=$(
        python3 "$SCRIPT_DIR/app/architecture_cli.py" files --content-kind guest "$@" 2>&1
    )
    _status=$?
    if (( _status != 0 )); then
        printf '%s\n' "$_native_output" >&2
        die "$arch_preflight_refused"
    fi
    : "${arch_guest_consent_title:=Foreign binaries found}"
    : "${arch_guest_consent_text:=This package embeds non-Linux binaries (Windows/macOS components, e.g. multi-platform libraries) that are inert data on Linux. Install it as declared guest content?}"
    _detail="${_native_output#"Architecture preflight refused: "}"
    if ! question "$arch_guest_consent_title" \
        "$arch_guest_consent_text\n\n$_detail" 420 240; then
        printf '%s\n' "$_native_output" >&2
        die "$arch_preflight_refused"
    fi
    ARCH_PREFLIGHT_GUEST=1
}

# --- LinuxToys Shell Library ---
# core modules automatically sourced

source "$SCRIPT_DIR/libs/sysinfo.bash"
source "$SCRIPT_DIR/libs/timefix.bash"
[ -n "$FS_OPS" ] && source "$SCRIPT_DIR/libs/fsops.bash"
[ -n "$PACKAGE_OPS" ] && source "$SCRIPT_DIR/libs/packages.bash"
[ -n "$BOOT_OPS" ] && source "$SCRIPT_DIR/libs/boot.bash"
[ -n "$MISC_OPS" ] && source "$SCRIPT_DIR/libs/misc.bash"
{ is_systemd && [ -n "$SYSD_OPS" ]; } && source "$SCRIPT_DIR/libs/sysd.bash"
[ -n "$HELPERS_OPS" ] && source "$SCRIPT_DIR/libs/helpers.bash"
[ -n "$NIX_OPS" ] && source "$SCRIPT_DIR/libs/nixsys.bash"
[ -n "$OPTIMIZER_OPS" ] && source "$SCRIPT_DIR/libs/optimizers.bash"

# GLib/libdbus clients (flatpak, gsettings, ...) connect to the session bus at
# startup; without an address they fall back to autolaunching dbus-launch,
# which is absent on stock GNOME installs and fails elsewhere. Launch contexts
# that strip the desktop environment (TTY, cron, systemd units) still have the
# per-user bus socket, so derive the address when it is missing.
if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" && -S "/run/user/${UID}/bus" ]]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${UID}/bus"
fi

# legacy explicit sourcing
summon_helpers() {
    [ -n "$HELPERS_OPS" ] && return 0
    source "$SCRIPT_DIR/libs/helpers.lib" || fatal "Helpers library not found"
}

summon_optimizers() {
    [ -n "$OPTIMIZER_OPS" ] && return 0
    source "$SCRIPT_DIR/libs/optimizers.lib" || fatal "Optimizers library not found"
}

# --- Internal dialog layer ---
# Every GUI message and selection is rendered by the app's own GTK helper, the
# same process model as the fallback password dialog. CLI/TUI (DISABLE_ZENITY)
# and headless runs keep their terminal implementations.
_dialog_can_run() {
    [[ "${DISABLE_ZENITY:-0}" != "1" ]] || return 1
    [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] || return 1
    [[ -f "${SCRIPT_DIR:-}/app/dialog_prompt.py" ]] || return 1
    type -P python3 >/dev/null 2>&1 || return 1
    return 0
}
_dialog_run() {
    _dialog_can_run || return 2

    local status
    GTK_A11Y=none \
    NO_AT_BRIDGE=1 \
    G_DEBUG="" \
    python3 "$SCRIPT_DIR/app/dialog_prompt.py" "$@" 2>/dev/null
    status=$?

    # 0 = accepted/success, 1 = cancelled/closed, anything else means the
    # helper could not display the dialog and callers fall back to the terminal.
    if (( status > 1 )); then
        printf 'W: internal dialog exited abnormally (status %d).\n' "$status" >&2
    fi
    return "$status"
}
# Compatibility names for synced catalog scripts written before the internal
# dialog layer. They route through the same helper; no zenity binary is used.
_zenity_can_run() { _dialog_can_run; }
_zenity_run() {
    local _status
    _dialog_run zenity "$@"
    _status=$?
    # Keep the historical zenity contract: only 0/1 reach callers.
    (( _status > 1 )) && return 1
    return "$_status"
}
# Wrapper for scripts that call zenity directly after sourcing this library.
zenity() {
    local -a _zargs=()
    local _arg _val _prev=""
    for _arg in "$@"; do
        case "$_arg" in
            --text=*)
                _val="${_arg#--text=}"
                _zargs+=("--text=$(_msg_unescape "$_val")")
                ;;
            --text)
                _zargs+=("--text")
                ;;
            *)
                if [ "$_prev" = "--text" ]; then
                    _zargs+=("$(_msg_unescape "$_arg")")
                else
                    _zargs+=("$_arg")
                fi
                ;;
        esac
        _prev="$_arg"
    done
    _zenity_run "${_zargs[@]}"
}

# privilege escalation
_SUDO_RUN0_PROBE_PATH=""
_SUDO_RUN0_PROBE_VALUE=""

# Recognize the run0 sudo shims even when the package installs itself as
# /usr/bin/sudo (run0-sudo-shim does this, and its binary name is then just
# "sudo"). unprivileged `--version` is safe for every implementation:
# classic sudo prints "Sudo version ...", sudo-rs prints "sudo-rs ...", and
# run0-sudo-shim prints "sudo <version>".
_sudo_command_looks_run0() {
    local sudo_path="${1:-}" resolved base version
    [ -n "$sudo_path" ] || return 1

    if [ "$sudo_path" = "$_SUDO_RUN0_PROBE_PATH" ]; then
        [ "$_SUDO_RUN0_PROBE_VALUE" = "1" ]
        return
    fi
    _SUDO_RUN0_PROBE_PATH="$sudo_path"
    _SUDO_RUN0_PROBE_VALUE=0

    resolved=$(readlink -f -- "$sudo_path" 2>/dev/null) || resolved="$sudo_path"
    base=$(basename -- "$resolved")
    case "$base" in
        run0|run0-sudo|run0-sudo-shim|run0-sudo-*|run0-shim)
            _SUDO_RUN0_PROBE_VALUE=1
            return 0
            ;;
    esac

    # Capture the whole banner and keep its first line: piping sudo into
    # `head -n1` would SIGPIPE the child and fail under the runners' pipefail.
    version=$("$sudo_path" --version 2>/dev/null) || version=""
    version=${version%%$'\n'*}
    case "$version" in
        sudo\ [0-9]*) _SUDO_RUN0_PROBE_VALUE=1 ;;
    esac
    [ "$_SUDO_RUN0_PROBE_VALUE" = "1" ]
}

_sudo_command_path() {
    local sudo_path run0_path

    sudo_path=$(type -P sudo 2>/dev/null) || sudo_path=""
    run0_path=$(type -P run0-sudo 2>/dev/null) \
        || run0_path=$(type -P run0-sudo-shim 2>/dev/null) \
        || run0_path=""

    # run0-wrappers commonly installs `sudo` as a symlink to run0-sudo. Use the
    # run0 backend when that is the implementation behind `sudo`, or when it
    # is the only available sudo-compatible command.
    if [[ -n "$run0_path" ]] && {
        [[ -z "$sudo_path" ]] || [[ "$sudo_path" -ef "$run0_path" ]]
    }; then
        printf '%s\n' "$run0_path"
    elif [[ -n "$sudo_path" ]]; then
        printf '%s\n' "$sudo_path"
    else
        return 127
    fi
}

_sudo_uses_run0_sudo() {
    local sudo_path="${1:-}" run0_path

    [[ -n "$sudo_path" ]] || return 1
    run0_path=$(type -P run0-sudo 2>/dev/null) \
        || run0_path=$(type -P run0-sudo-shim 2>/dev/null) \
        || run0_path=""
    if [[ -n "$run0_path" && "$sudo_path" -ef "$run0_path" ]]; then
        return 0
    fi
    _sudo_command_looks_run0 "$sudo_path"
}

# --- Polkit-first privilege session ---------------------------------------
# The first escalation authenticates through polkit: pkexec starts a
# short-lived root broker (app/privilege_session.py) that remembers the
# authorization for a sliding timeout. Every later command is sent to that
# broker, so long package transactions do not re-prompt and hosts without sudo
# still have a working escalation path. If polkit is unavailable, askpass falls
# back to its password prompt + sudo (or the run0-sudo shim where present).
#
# Client exit codes:
#   0 = success
#   2 = command execution/protocol failure
#   3 = no polkit session available (caller should use the sudo fallback)
#   4 = polkit authorization refused or cancelled
_lt_priv_client_script() {
    local candidate="${LINUXTOYS_PRIV_CLIENT:-${SCRIPT_DIR:-}/app/privilege_client.py}"
    [[ -n "$candidate" && -f "$candidate" ]] || return 1
    printf '%s\n' "$candidate"
}

_lt_priv_client() {
    local script python
    script=$(_lt_priv_client_script) || return 127
    python=$(type -P python3 2>/dev/null) || return 127
    "$python" "$script" "$@"
}

_lt_priv_status() {
    _lt_priv_client status >/dev/null 2>&1
}

_lt_priv_ensure() {
    _lt_priv_client ensure
}

_lt_priv_run() {
    _lt_priv_client run -- "$@"
}

_lt_priv_mark_validated() {
    [[ -n ${LINUXTOYS_CHECKLIST:-} ]] && touch "$1" 2>/dev/null || true
}

# A sudo shim for user-space tools that invoke sudo directly (paru/pamac/make).
# The exported sudo function covers Bash scripts; these helpers exec binaries
# or run their own shell, so a scoped PATH entry is needed. The shim forwards
# to the broker and falls back to the real sudo binary only when no session is
# available. It is never added to the global PATH.
_lt_priv_sudo_shim() {
    local dir python client real_sudo
    if [[ -n "${XDG_RUNTIME_DIR:-}" ]]; then
        dir="$XDG_RUNTIME_DIR/linuxtoys/bin"
    else
        dir="${TMPDIR:-/tmp}/linuxtoys-${UID}/bin"
    fi
    client=$(_lt_priv_client_script) || return 1
    python=$(type -P python3 2>/dev/null) || return 1
    real_sudo=$(_lt_real_sudo_path)
    mkdir -p -- "$dir" || return 1
    dir=$(cd -- "$dir" 2>/dev/null && pwd) || return 1
    # Never point the fallback at the shim itself (a nested call can see it on
    # PATH); an empty value means "no real sudo", not recursion.
    case "$real_sudo" in
        "$dir/sudo"|*/linuxtoys/bin/sudo) real_sudo="" ;;
    esac
    chmod 700 -- "$dir" 2>/dev/null || true
    chmod 700 -- "${dir%/*}" 2>/dev/null || true
    rm -f -- "$dir/sudo" 2>/dev/null || true
    {
        printf '#!/usr/bin/env bash\n'
        printf 'python=%q\nclient=%q\nreal_sudo=%q\n' \
            "$python" "$client" "$real_sudo"
        cat <<'SHIM'
if [[ -n "$real_sudo" ]] && "$real_sudo" -n true 2>/dev/null; then
    exec "$real_sudo" "$@"
fi
if [[ -z "$real_sudo" && "${LINUXTOYS_PRIV_DISABLE:-0}" != "1" && ( "${1:-}" == "--version" || "${1:-}" == "-V" ) ]]; then
    printf 'Sudo version 1.9.15p5 (LinuxToys polkit shim)\n'
    exit 0
fi
"$python" "$client" sudo -- "$@"
status=$?
if (( status == 3 )); then
    if [[ -n "$real_sudo" ]]; then
        exec "$real_sudo" "$@"
    fi
    printf 'sudo: no administrative authentication method is available\n' >&2
    exit 1
fi
if (( status == 4 )); then
    exit 126
fi
exit "$status"
SHIM
    } > "$dir/sudo" || return 1
    chmod 700 -- "$dir/sudo" || return 1
    printf '%s\n' "$dir"
}

# Run a package-helper invocation with the broker sudo shim on PATH. Used only
# for user-space tools that call the sudo binary themselves
# (paru/pamac/make/makepkg); the global PATH is never altered. Creating the
# shim does not authenticate or prompt: the wrapper only falls back to the real
# sudo ticket, or opens a polkit session when a tool actually invokes sudo.
_lt_priv_with_shim() {
    local dir
    if dir=$(_lt_priv_sudo_shim) && [[ -n "$dir" ]]; then
        PATH="$dir:$PATH" "$@"
    else
        "$@"
    fi
}

# Return the sudo-compatible binary available on this host, including the
# run0 wrappers that do not install a `sudo` symlink. Self-contained so the
# exported sudo function can use it from child shells too.
_lt_real_sudo_path() {
    local path
    path=$(type -P sudo 2>/dev/null) || path=""
    if [[ -z "$path" ]]; then
        path=$(type -P run0-sudo 2>/dev/null) \
            || path=$(type -P run0-sudo-shim 2>/dev/null) \
            || path=""
    fi
    printf '%s\n' "$path"
}

# Self-contained wrapper for catalog `sudo` calls. It is exported so child
# Bash scripts (vendor installers, downloaded setup scripts) that call `sudo`
# join the same broker. When no polkit session is available the real sudo
# binary keeps its normal behavior.
_lt_sudo_dispatch() {
    local script python real_sudo status

    # A cached sudo ticket is already an authorization; use it before asking
    # polkit again. This also keeps `sudo -k` able to clear that ticket.
    real_sudo=$(_lt_real_sudo_path)
    if [[ -n "$real_sudo" ]] && command "$real_sudo" -n true 2>/dev/null; then
        command "$real_sudo" "$@"
        return $?
    fi
    if [[ -z "$real_sudo" && ( "${1:-}" == "--version" || "${1:-}" == "-V" ) ]] \
        && _lt_priv_status; then
        printf 'Sudo version 1.9.15p5 (LinuxToys polkit shim)\n'
        return 0
    fi

    script="${LINUXTOYS_PRIV_CLIENT:-${SCRIPT_DIR:-}/app/privilege_client.py}"
    [[ -n "$script" && -f "$script" ]] || script=""
    if [[ -n "$script" ]]; then
        python=$(type -P python3 2>/dev/null) || python=""
    fi
    if [[ -n "$script" && -n "$python" ]]; then
        if "$python" "$script" sudo -- "$@"; then
            return 0
        else
            status=$?
        fi
        if (( status != 3 )); then
            if (( status == 4 )); then
                printf 'sudo: authentication cancelled\n' >&2
                return 126
            fi
            return "$status"
        fi
    fi

    real_sudo=$(_lt_real_sudo_path)
    if [[ -n "$real_sudo" ]]; then
        command "$real_sudo" "$@"
        return $?
    fi
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
        return $?
    fi
    printf 'sudo: no administrative authentication method is available\n' >&2
    return 1
}

sudo() {
    _lt_sudo_dispatch "$@"
}
export -f _lt_real_sudo_path _lt_priv_client_script _lt_priv_client \
    _lt_priv_status _lt_sudo_dispatch sudo

askpass() {
    local mode="${1:-sudo}"
    shift || true

    local title="LinuxToys"
    [[ "$mode" == "command" ]] || title="${1:-LinuxToys}"
    local prompt_text=""
    [[ "$mode" == "password" ]] && prompt_text="${2:-}"
    local _pass=""
    local sudo_cmd=""
    local sudo_shim_dir=""
    local max_attempts=3
    local attempts=0
    local marker="${TMPDIR:-/tmp}/linuxtoys_sudo_validated-${UID}"

    case "$mode" in
        password)
            # A GUI session gets LinuxToys' own GTK dialog. CLI/TUI sessions
            # (and headless launches) read the password from the controlling
            # terminal, which the TUI's password screen services through the
            # PTY.
            if [[ ${DISABLE_ZENITY:-0} == "1" ]] \
                || [[ -z "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
                [[ -t 0 ]] || return 1

                [[ -z "$prompt_text" ]] \
                    || printf '%s\n' "$prompt_text" >&2
                read -rsp "Password: " _pass || return 1
                printf '\n' >&2
            else
                local password_helper="${SCRIPT_DIR:-}/app/password_prompt.py"
                [[ -f "$password_helper" ]] || return 1
                type -P python3 >/dev/null 2>&1 || return 1

                local -a password_args=("--title=$title")
                [[ -z "$prompt_text" ]] \
                    || password_args+=("--text=$prompt_text")
                GTK_A11Y=none NO_AT_BRIDGE=1 G_DEBUG="" \
                    python3 "$password_helper" "${password_args[@]}" || return 1
                return 0
            fi

            [[ -n "$_pass" ]] || return 1
            printf '%s' "$_pass"
            ;;

        sudo)
            if [ "$(id -u)" -eq 0 ]; then
                timefix_afterauth || true
                return 0
            fi

            # An active polkit session, or an existing sudo ticket, is already
            # authorized. Never open a second prompt in either case.
            if _lt_priv_status; then
                _lt_priv_mark_validated "$marker"
                timefix_afterauth || true
                return 0
            fi

            sudo_cmd=$(_sudo_command_path 2>/dev/null) || sudo_cmd=""
            if [[ -n "$sudo_cmd" ]] && "$sudo_cmd" -n true 2>/dev/null; then
                timefix_afterauth || true
                return 0
            fi

            # Remove a stale informational marker.
            rm -f "$marker" 2>/dev/null || true

            # Polkit first: pkexec opens a short-lived broker that retains the
            # authorization for LINUXTOYS_PRIV_TIMEOUT seconds (sliding). A
            # refusal (4) is a user decision, so do not open a second prompt;
            # only an unavailable session (3) falls through to run0-sudo or
            # the password + sudo compatibility path.
            if _lt_priv_ensure; then
                _lt_priv_mark_validated "$marker"
                timefix_afterauth || true
                return 0
            else
                local polkit_status=$?
            fi
            if (( polkit_status == 4 )); then
                _msg error \
                    "Authorization failed or was cancelled." \
                    "Authentication Failed"
                exit 100
            fi

            if [[ -z "$sudo_cmd" ]]; then
                _msg error \
                    "No administrative authentication method is available. Configure polkit (pkexec) or install sudo." \
                    "Authentication Failed"
                exit 100
            fi

            # run0-sudo delegates authentication to polkit; it does not accept
            # sudo's password-on-stdin options. Let the polkit agent handle the
            # prompt instead of opening LinuxToys' password dialog.
            if _sudo_uses_run0_sudo "$sudo_cmd"; then
                if ! "$sudo_cmd" -v; then
                    _msg error \
                        "Authorization failed or was cancelled." \
                        "Authentication Failed"
                    exit 100
                fi

                _lt_priv_mark_validated "$marker"
                timefix_afterauth || true

                return 0
            fi

            if [[ ${DISABLE_ZENITY:-0} == "1" ]]; then
                while (( attempts < max_attempts )); do
                    _pass=$(askpass password "$title") || return 1

                    if printf '%s\n' "$_pass" |
                        "$sudo_cmd" -S -p '' -v >/dev/null 2>&1; then
                        unset _pass

                        _lt_priv_mark_validated "$marker"

                        timefix_afterauth || true

                        return 0
                    fi

                    unset _pass
                    ((attempts++))

                    printf '❌ Wrong password. Attempts: %d/%d.\n' \
                        "$attempts" "$max_attempts" >&2
                done

                _msg error \
                    "❌ Wrong password or sudo failed (max attempts reached)." \
                    "Authentication Failed"
                exit 100
            fi

            _pass=$(askpass password "$title") || {
                _msg error \
                    "Password dialog cancelled or could not be displayed." \
                    "Authentication Failed"
                exit 100
            }

            if command -v sudo-rs >/dev/null 2>&1; then
                if ! printf '%s\n' "$_pass" |
                    sudo-rs -Sv >/dev/null 2>&1; then
                    unset _pass

                    _msg error \
                        "Wrong password or authentication failed." \
                        "Authentication Failed"
                    exit 100
                fi
            else
                if ! printf '%s\n' "$_pass" |
                    "$sudo_cmd" -S -p '' -v >/dev/null 2>&1; then
                    unset _pass

                    _msg error \
                        "Wrong password or authentication failed." \
                        "Authentication Failed"
                    exit 100
                fi
            fi

            unset _pass

            _lt_priv_mark_validated "$marker"

            timefix_afterauth || true

            return 0
            ;;

        command)
            if [ "$(id -u)" -eq 0 ]; then
                (( $# > 0 )) || {
                    printf 'askpass command: command not provided\n' >&2
                    return 2
                }
                "$@"
                return $?
            fi

            if (( $# > 0 )) && _lt_priv_status; then
                # A broker session is already root; the command cannot need a
                # sudo password of its own. This is also the only route that
                # works on sudo-less hosts.
                _lt_priv_run "$@"
                return $?
            fi

            sudo_cmd=$(_sudo_command_path) || sudo_cmd=""
            if [[ -z "$sudo_cmd" ]]; then
                printf 'askpass command: no polkit session, sudo or run0-sudo command found\n' >&2
                return 127
            fi
            # A cached sudo ticket already authorizes the command's own sudo
            # calls; run it as the user without opening a password dialog.
            if "$sudo_cmd" -n true 2>/dev/null; then
                "$@"
                return $?
            fi

            # run0-sudo authenticates through polkit, so don't collect a
            # password that it cannot consume via SUDO_ASKPASS. Put a sudo
            # symlink first in PATH so nested commands use the same backend.
            if [[ -n "$sudo_cmd" ]] && _sudo_uses_run0_sudo "$sudo_cmd"; then
                [[ "$sudo_cmd" == /* ]] || sudo_cmd="$PWD/$sudo_cmd"

                (
                    (( $# > 0 )) || {
                        printf 'askpass command: command not provided\n' >&2
                        exit 2
                    }
                    local command_status

                    sudo_shim_dir=$(mktemp -d "${TMPDIR:-/tmp}/linuxtoys-run0.XXXXXX") || exit 1
                    trap 'rm -rf -- "$sudo_shim_dir"' EXIT
                    trap 'exit 129' HUP
                    trap 'exit 130' INT
                    trap 'exit 143' TERM
                    chmod 700 "$sudo_shim_dir" || exit 1
                    ln -s -- "$sudo_cmd" "$sudo_shim_dir/sudo" || exit 1
                    unset SUDO_ASKPASS

                    if ! "$sudo_cmd" -v; then
                        _msg error \
                            "Authorization failed or was cancelled." \
                            "Authentication Failed"
                        exit 100
                    fi

                    if PATH="$sudo_shim_dir${PATH:+:$PATH}" "$@"; then
                        command_status=0
                    else
                        command_status=$?
                    fi
                    exit "$command_status"
                )
                return $?
            fi

            # Isolate helper state and traps from the calling script.
            (
                (( $# > 0 )) || {
                    printf 'askpass command: command not provided\n' >&2
                    exit 2
                }
                local askpass_dir askpass_fifo askpass_request askpass_helper feeder_pid=""
                local command_status
                askpass_dir=$(mktemp -d "${TMPDIR:-/tmp}/linuxtoys-askpass.XXXXXX") || exit 1
                trap '
                    if [[ -n "$feeder_pid" ]]; then
                        kill "$feeder_pid" 2>/dev/null || true
                        wait "$feeder_pid" 2>/dev/null || true
                    fi
                    unset _pass
                    rm -rf -- "$askpass_dir"
                ' EXIT
                trap 'exit 129' HUP
                trap 'exit 130' INT
                trap 'exit 143' TERM

                _pass=$(askpass password "$title") || exit 1
                chmod 700 "$askpass_dir" || exit 1
                askpass_fifo="$askpass_dir/password"
                askpass_request="$askpass_dir/request"
                askpass_helper="$askpass_dir/askpass"
                mkfifo -m 600 "$askpass_fifo" "$askpass_request" || exit 1
                # Quote the FIFO path as Bash syntax, including unusual TMPDIRs.
                {
                    printf '#!/usr/bin/env bash\n'
                    printf 'printf '\''request\n'\'' > %q || exit 1\n' "$askpass_request"
                    printf 'IFS= read -r password < %q || exit 1\n' "$askpass_fifo"
                    printf 'printf '\''%%s\n'\'' "$password"\nunset password\n'
                } > "$askpass_helper" || exit 1
                chmod 700 "$askpass_helper" || exit 1
                (
                    trap - EXIT HUP INT TERM
                    while IFS= read -r request < "$askpass_request"; do
                        printf '%s\n' "$_pass" > "$askpass_fifo" || exit 0
                    done
                ) &
                feeder_pid=$!
                unset _pass
                # An explicit conditional permits cleanup even under set -e.
                if SUDO_ASKPASS="$askpass_helper" "$@"; then
                    command_status=0
                else
                    command_status=$?
                fi
                exit "$command_status"
            )
            return $?
            ;;

        *)
            printf 'askpass: unknown mode: %s\n' "$mode" >&2
            return 2
            ;;
    esac
}


# Drop AppImage-mounted data directories from a colon-separated XDG dir list.
# quick-sharun prepends $APPDIR/share (under /tmp/.mount_* for a mounted
# AppImage) to XDG_DATA_DIRS. GLib/dconf scan every entry for dconf/profile/user,
# and a FUSE AppImage mount is only readable by the user that mounted it, so any
# elevated client (root) opening it logs "dconf-WARNING **: Unable to open
# /tmp/.mount_*/share/dconf/profile/user: Permission denied" even though the
# command succeeds. Host commands also should not inherit the bundle's own data
# dirs. A stale mount left in the caller's session environment is dropped too.
_lt_filter_appimage_dirs() {
    local _value="${1-}" _entry _out=""
    local -a _parts=()

    IFS=: read -r -a _parts <<< "$_value"
    for _entry in "${_parts[@]}"; do
        [[ -n $_entry ]] || continue
        case "$_entry" in
            /tmp/.mount_*) continue ;;
        esac
        if [[ -n ${APPDIR:-} ]]; then
            case "$_entry" in
                "$APPDIR"|"$APPDIR"/*) continue ;;
            esac
        fi
        if [[ -n ${SHARUN_DIR:-} ]]; then
            case "$_entry" in
                "$SHARUN_DIR"|"$SHARUN_DIR"/*) continue ;;
            esac
        fi
        if [[ -n ${LINUXTOYS_APPIMAGE_DIR:-} ]]; then
            case "$_entry" in
                "$LINUXTOYS_APPIMAGE_DIR"|"$LINUXTOYS_APPIMAGE_DIR"/*) continue ;;
            esac
        fi
        _out="${_out:+$_out:}$_entry"
    done
    printf '%s' "$_out"
}

# Privileged command wrapper. Library helpers should use sudo_ instead of calling
# askpass directly: authentication is validated immediately before escalation.
# A live polkit broker is preferred over sudo; sudo remains the compatibility
# fallback (and the only path on hosts where polkit is unavailable).
sudo_() {
    local sudo_cmd elevated_dirs flatpak_export_dir status

    if [ "$(id -u)" -eq 0 ]; then
        "$@"
        return $?
    fi

    askpass sudo || return $?
    if _lt_priv_status; then
        if _lt_priv_run "$@"; then
            return 0
        else
            status=$?
        fi
        (( status == 3 )) || return $status
    fi

    sudo_cmd=$(_sudo_command_path) || return $?
    # Package scriptlets and status dialogs run GLib/libdbus clients that reach
    # for the session bus; sudo's env_reset makes them autolaunch dbus-launch,
    # which is missing on stock GNOME installs and fails elsewhere. Forward the
    # desktop session bus when the script has one.
    #
    # flatpak's CLI also warns when its export directories are missing from
    # XDG_DATA_DIRS; sudo's env_reset strips them, so every elevated flatpak
    # call printed a false "not in the search path" warning even on correctly
    # configured sessions. Rebuild the value for the elevated context instead
    # of forwarding user data paths (root's home differs from the caller's).
    elevated_dirs="$(_lt_filter_appimage_dirs "${XDG_DATA_DIRS:-/usr/local/share:/usr/share}")"
    [[ -n "$elevated_dirs" ]] || elevated_dirs="/usr/local/share:/usr/share"
    for flatpak_export_dir in \
        /var/lib/flatpak/exports/share \
        /root/.local/share/flatpak/exports/share
    do
        case ":$elevated_dirs:" in
            *:"$flatpak_export_dir":*) ;;
            *) elevated_dirs="$elevated_dirs:$flatpak_export_dir" ;;
        esac
    done

    if [[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
        "$sudo_cmd" env DBUS_SESSION_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" \
            XDG_DATA_DIRS="$elevated_dirs" \
            DEBIAN_FRONTEND="${DEBIAN_FRONTEND:-noninteractive}" "$@"
    else
        "$sudo_cmd" env XDG_DATA_DIRS="$elevated_dirs" \
            DEBIAN_FRONTEND="${DEBIAN_FRONTEND:-noninteractive}" "$@"
    fi
}

# Convert escape sequences callers embed in message text (e.g. "\n") into
# real characters. The dialogs and plain echo do not interpret these escapes,
# so without this the sequences would be shown literally to the user.
_msg_unescape() {
    printf '%b' "${1-}"
}

# --- MCP agent dialog passthrough ------------------------------------------
# The MCP agent server sets these for script runs it drives, so dialogs can
# never block a run nobody may be clicking and the agent relays warnings:
#   LT_AGENT_MODE=1        the run is agent-managed (never set by GUI/CLI)
#   LT_AGENT_EVENTS=path   dialog events append here: "kind\ttext" lines,
#                          kind = warn | error | prompt; the service parses
#                          them into get_job payload for the agent
#   LT_AGENT_ANSWERS=path  optional "key\tanswer" line file prepared by the
#                          service: one entry per pre-asked question, with
#                          yes/no ("yes"/"no"), one radio option, or a list
#                          selection whose lines are joined with \x1f
# Event capture keys and answer lookup both pass through _lt_agent_clean, so
# both ends see the same bytes. Outside the agent none of these are set and
# every dialog behaves exactly as before.
_lt_agent_active() {
    [[ -n "$LT_AGENT_MODE" ]]
}

_lt_agent_clean() {
    local _s="${1-}"
    _s="${_s//$'\t'/ }"
    _s="${_s//$'\r'/ }"
    _s="${_s//$'\n'/ }"
    _s="${_s//$'\x1f'/ }"
    printf '%s' "$_s"
}

_lt_agent_event() {
    [ -n "$LT_AGENT_EVENTS" ] || return 0
    printf '%s\t%s\n' "$1" "$(_lt_agent_clean "$2")" >> "$LT_AGENT_EVENTS" 2>/dev/null || true
}

# Prepared-answer lookup for one prompt (fields: kind, then every prompt
# field as the service recorded it). Echoes the answer when found; the
# newest matching entry wins when a file repeats a key.
_lt_agent_lookup() {
    [ -n "$LT_AGENT_ANSWERS" ] && [ -f "$LT_AGENT_ANSWERS" ] || return 1
    local key line found=0 answer part sep=$'\x1f'
    key="$(_lt_agent_clean "$1")"
    shift
    for part in "$@"; do
        key="${key}${sep}$(_lt_agent_clean "$part")"
    done
    while IFS= read -r line || [ -n "$line" ]; do
        part="${line#"$key"}"
        if [[ "$part" != "$line" && "${part:0:1}" == $'\t' ]]; then
            answer="${part:1}"
            found=1
        fi
    done < "$LT_AGENT_ANSWERS"
    [ "$found" = 1 ] || return 1
    printf '%s\n' "$answer"
    return 0
}

# Unified message handler
_msg() {
    local type="$1"
    local text
    text="$(_msg_unescape "$2")"
    local title="${3:-LinuxToys}"

    if [[ "${DISABLE_ZENITY:-0}" == "1" ]]; then
        return 0
    fi

    if _lt_agent_active; then
        # Informational dialogs are omitted in agent runs: the text stays in
        # the job log for the agent instead. warn()/error()/die() intercept
        # _msg in agent mode themselves, so only info reaches here.
        echo "$text"
        return 0
    fi

    case "$type" in
        # Echo before the dialog so the terminal buffer always holds the
        # message for bug reporting; the dialog is purely the visible surface.
        info|warning|error)
            echo "$text"
            _dialog_run message "--type=$type" "--title=$title" \
                "--text=$text" --width=360 --height=300 || true
            ;;
        *)       echo "$text" ;;
    esac
}

# message presets
# question TITLE TEXT [WIDTH [HEIGHT]] [--ok-label LABEL] [--cancel-label LABEL]
question() {
    local title="${1:-LinuxToys}"
    local text
    text="$(_msg_unescape "${2-}")"
    local width=360 height=300
    local ok_label="" cancel_label=""
    local _reply _status

    if (( $# >= 2 )); then shift 2; else shift $#; fi
    if (( $# > 0 )) && [[ "$1" =~ ^[0-9]+$ ]]; then
        width="$1"
        shift
    fi
    if (( $# > 0 )) && [[ "$1" =~ ^[0-9]+$ ]]; then
        height="$1"
        shift
    fi
    while (( $# > 0 )); do
        case "$1" in
            --ok-label)
                ok_label="${2-}"
                if (( $# >= 2 )); then shift 2; else shift $#; fi
                ;;
            --ok-label=*) ok_label="${1#*=}"; shift ;;
            --cancel-label)
                cancel_label="${2-}"
                if (( $# >= 2 )); then shift 2; else shift $#; fi
                ;;
            --cancel-label=*) cancel_label="${1#*=}"; shift ;;
            --width)
                width="${2-$width}"
                if (( $# >= 2 )); then shift 2; else shift $#; fi
                ;;
            --width=*) width="${1#*=}"; shift ;;
            --height)
                height="${2-$height}"
                if (( $# >= 2 )); then shift 2; else shift $#; fi
                ;;
            --height=*) height="${1#*=}"; shift ;;
            *) shift ;;
        esac
    done

    if _lt_agent_active; then
        # Preset answers replace the dialog: the service validated the user's
        # choice ("yes"/"no") when queueing this run. Without one, log a
        # prompt event and show the dialog live (pass-up for prompts the
        # agent could not pre-ask); the agent tells the user about it.
        if _reply=$(_lt_agent_lookup question "$title" "$text"); then
            { [ "$_reply" = "yes" ] && return 0; } || return 1
        fi
        _lt_agent_event prompt "question: $title ($text)"
    fi

    if _dialog_can_run; then
        local -a _args=(
            question "--title=$title" "--text=$text"
            "--width=$width" "--height=$height"
        )
        [[ -z "$ok_label" ]] || _args+=("--ok-label=$ok_label")
        [[ -z "$cancel_label" ]] || _args+=("--cancel-label=$cancel_label")
        _dialog_run "${_args[@]}"
        _status=$?
        (( _status <= 1 )) && return "$_status"
    fi

    read -r -p "$text [y/N] " _reply || return 1
    [[ "$_reply" =~ ^[Yy]$ ]]
}

# Prints terminal prompts for the selectors: on the terminal stdin is attached
# to when there is one (so callers that silence stderr still show the menu),
# otherwise on stderr. Arguments are printf arguments.
_cli_out() {
    if [[ -t 0 ]] && { : >/dev/fd/0; } 2>/dev/null; then
        printf "$@" >/dev/fd/0
    else
        printf "$@" >&2
    fi
}

# Terminal selection behind radioselect/listselect when no dialog can be shown
# (CLI, TUI). Shows the title, the question and the numbered options, then
# reads the choice from stdin. Radio prints the chosen label; list prints one
# label per line. Returns 1 when nothing is chosen, which is the cancel status
# of the dialogs. Agent runs never prompt: their answers come from the
# prepared-answers file.
_cli_select() {
    local mode="$1" title="$2" text="$3" preselect="$4"
    shift 4
    local -a options=("$@") defaults=() toks=() picks=()
    local -A seen=()
    local reply tok index

    (( ${#options[@]} > 0 )) || return 1
    if _lt_agent_active; then
        return 1
    fi

    if [[ -n "$title" ]]; then
        _cli_out '\n%s\n' "$title"
    fi
    if [[ -n "$text" ]]; then
        _cli_out '%s\n' "$text"
    fi
    for index in "${!options[@]}"; do
        _cli_out '  %d) %s\n' "$((index + 1))" "${options[index]}"
    done

    if [[ "$mode" == radio ]]; then
        if [[ "$preselect" == none ]]; then
            _cli_out 'Selection: '
        else
            _cli_out 'Selection [1]: '
        fi
        read -r reply || return 1
        reply="${reply//[[:space:]]/}"
        if [[ "$preselect" != none ]]; then
            reply="${reply:-1}"
        fi
        [[ "$reply" =~ ^[0-9]+$ ]] || return 1
        reply=$(( 10#$reply ))
        (( reply >= 1 && reply <= ${#options[@]} )) || return 1
        printf '%s\n' "${options[reply - 1]}"
        return 0
    fi

    if [[ "$preselect" == all ]]; then
        for (( index = 1; index <= ${#options[@]}; index++ )); do
            defaults+=("$index")
        done
        _cli_out 'Selections (space or comma separated; Enter keeps all): '
    else
        _cli_out 'Selections (space or comma separated): '
    fi
    read -r reply || return 1
    if [[ -z "${reply//[[:space:]]/}" ]]; then
        reply="${defaults[*]-}"
    fi
    reply="${reply//,/ }"
    read -r -a toks <<< "$reply"
    (( ${#toks[@]} > 0 )) || return 1
    for tok in "${toks[@]}"; do
        [[ "$tok" =~ ^[0-9]+$ ]] || return 1
        tok=$(( 10#$tok ))
        (( tok >= 1 && tok <= ${#options[@]} )) || return 1
        if [[ -z "${seen[$tok]-}" ]]; then
            seen[$tok]=1
            picks+=("${options[tok - 1]}")
        fi
    done
    printf '%s\n' "${picks[@]}"
    return 0
}

# radioselect [--title TITLE] [--text TEXT] [--no-default] [--] OPTION...
# Shared option parsing for radioselect/listselect: fills SELECT_TITLE,
# SELECT_TEXT and SELECT_FLAG ("1" when $2 — the selector-specific boolean
# option, possibly empty — was given), and appends the remaining choices to
# the array named by $1. Returns 1 on malformed options or no choices.
_select_parse_options() {
    local -n _choices_ref="$1"
    local _bool_flag="$2"
    shift 2
    SELECT_TITLE="LinuxToys"
    SELECT_TEXT=""
    SELECT_FLAG=""
    _choices_ref=()
    while (( $# > 0 )); do
        case "$1" in
            --title)
                (( $# >= 2 )) || return 1
                SELECT_TITLE="$2"
                shift 2
                ;;
            --text)
                (( $# >= 2 )) || return 1
                SELECT_TEXT="$(_msg_unescape "$2")"
                shift 2
                ;;
            "$_bool_flag")
                SELECT_FLAG="1"
                shift
                ;;
            --)
                shift
                break
                ;;
            *)
                break
                ;;
        esac
    done
    _choices_ref=("$@")
    (( ${#_choices_ref[@]} > 0 )) || return 1
}

# radioselect [--title TITLE] [--text TEXT] [--no-default] [--] OPTION...
# The first option starts selected unless --no-default is given: then nothing
# is selected and Enter cancels.
radioselect() {
    local -a _options=()
    _select_parse_options _options --no-default "$@" || return 1
    local title="$SELECT_TITLE" text="$SELECT_TEXT" nodefault="$SELECT_FLAG"
    set -- "${_options[@]}"

    if _lt_agent_active; then
        local _pref
        if _pref=$(_lt_agent_lookup radio "$@"); then
            printf '%s\n' "$_pref"
            return 0
        fi
        _lt_agent_event prompt "radio-select: $*"
    fi

    if _dialog_can_run; then
        local -a _args=(radio "--title=$title" "--text=$text")
        [[ -z "$nodefault" ]] || _args+=(--no-default)
        _args+=(--)
        _args+=("$@")
        _dialog_run "${_args[@]}"
        local _status=$?
        (( _status <= 1 )) && return "$_status"
    fi

    _cli_select radio "$title" "$text" "${nodefault:+none}" "$@"
}

# listselect [--title TITLE] [--text TEXT] [--all] [--] OPTION...
# --all starts with every option checked; Enter keeps those on the terminal.
listselect() {
    local -a _options=()
    _select_parse_options _options --all "$@" || return 1
    local title="$SELECT_TITLE" text="$SELECT_TEXT" preselect=""
    [[ -n "$SELECT_FLAG" ]] && preselect=all
    set -- "${_options[@]}"

    if _lt_agent_active; then
        local _pref _sep=$'\x1f' _nl=$'\n'
        if _pref=$(_lt_agent_lookup list "$@"); then
            # Selections reach the answers file joined on \x1f (line file
            # format); re-emit one per line, like the dialog's output.
            printf '%s\n' "${_pref//$_sep/$_nl}"
            return 0
        fi
        _lt_agent_event prompt "multi-select: $*"
    fi

    if _dialog_can_run; then
        local -a _args=(checklist "--title=$title" "--text=$text")
        [[ "$preselect" != "all" ]] || _args+=(--all)
        _args+=(--)
        _args+=("$@")
        _dialog_run "${_args[@]}"
        local _status=$?
        (( _status <= 1 )) && return "$_status"
    fi

    _cli_select list "$title" "$text" "$preselect" "$@"
}

# Terminal entry behind userinput when no dialog can be shown (CLI, TUI).
# Enter keeps the default. Agent runs never prompt (see userinput).
_cli_input() {
    local title="$1" text="$2" default="$3" reply

    if _lt_agent_active; then
        return 1
    fi

    if [[ -n "$title" ]]; then
        _cli_out '\n%s\n' "$title"
    fi
    if [[ -n "$text" ]]; then
        _cli_out '%s\n' "$text"
    fi
    if [[ -n "$default" ]]; then
        _cli_out 'Entry [%s]: ' "$default"
    else
        _cli_out 'Entry: '
    fi

    IFS= read -r reply || return 1
    if [[ -z "$reply" ]]; then
        reply="$default"
    fi
    printf '%s\n' "$reply"
    return 0
}

# userinput [--title TITLE] [--text TEXT] [--default VALUE]
# Asks for one line of text and prints it. Returns 0 with the entry, which is
# empty when nothing was typed and there is no default; returns 1 when the user
# cancels or no input can be read. Each option takes `--opt VALUE` or
# `--opt=VALUE`. In agent runs a prompt the service pre-asked is answered from
# the prepared answers; any other prompt is logged and shown live, the way
# question() handles prompts it could not pre-ask.
userinput() {
    local title="LinuxToys" text="" default="" _opt _val

    while (( $# > 0 )); do
        case "$1" in
            --title=*|--text=*|--default=*)
                _opt="${1%%=*}"
                _val="${1#*=}"
                shift
                ;;
            --title|--text|--default)
                (( $# >= 2 )) || return 1
                _opt="$1"
                _val="$2"
                shift 2
                ;;
            *)
                return 1
                ;;
        esac
        case "$_opt" in
            --title) title="$_val" ;;
            --text) text="$(_msg_unescape "$_val")" ;;
            --default) default="$_val" ;;
        esac
    done

    if _lt_agent_active; then
        local _pref
        if _pref=$(_lt_agent_lookup input "$title" "$text" "$default"); then
            printf '%s\n' "$_pref"
            return 0
        fi
        _lt_agent_event prompt "input: $title ($text)"
    fi

    if _dialog_can_run; then
        local -a _args=(entry "--title=$title" "--text=$text" "--default=$default")
        _dialog_run "${_args[@]}"
        local _status=$?
        (( _status <= 1 )) && return "$_status"
    fi

    _cli_input "$title" "$text" "$default"
}

# textinfo [--title TITLE] [--text TEXT] [--file PATH] [--checkbox LABEL]
# Scrollable read-only text dialog with an optional acknowledgement checkbox.
# CLI/TUI runs print the text, matching the old zenity fallback behaviour.
textinfo() {
    local title="LinuxToys" text="" file="" checkbox=""
    local _opt _val _status

    while (( $# > 0 )); do
        case "$1" in
            --title=*|--text=*|--file=*|--checkbox=*)
                _opt="${1%%=*}"
                _val="${1#*=}"
                shift
                ;;
            --title|--text|--file|--checkbox)
                (( $# >= 2 )) || return 1
                _opt="$1"
                _val="$2"
                shift 2
                ;;
            *)
                return 1
                ;;
        esac
        case "$_opt" in
            --title) title="$_val" ;;
            --text) text="$(_msg_unescape "$_val")" ;;
            --file) file="$_val" ;;
            --checkbox) checkbox="$_val" ;;
        esac
    done

    if _lt_agent_active; then
        if [[ -n "$file" ]]; then
            cat "$file"
        else
            printf '%s\n' "$text"
        fi
        return 0
    fi

    if _dialog_can_run; then
        local -a _args=(textinfo "--title=$title")
        [[ -z "$text" ]] || _args+=("--text=$text")
        [[ -z "$file" ]] || _args+=("--file=$file")
        [[ -z "$checkbox" ]] || _args+=("--checkbox=$checkbox")
        _dialog_run "${_args[@]}"
        _status=$?
        (( _status <= 1 )) && return "$_status"
    fi

    if [[ -n "$file" ]]; then
        cat "$file"
    else
        printf '%s\n' "$text"
    fi
    return 0
}

info() {
    { { [ -n "$CALLED_SCRIPT" ] && { [ "$1" = "$finishmsg" ] || [ "$1" = "$rebootmsg" ]; }; } && return 0; } || true
    if [ -n "$CHECKLIST_RUN" ]; then
        _msg_unescape "$1"; echo
    else
        _msg info "$1";
    fi
}
warn() {
    if _lt_agent_active; then
        # Structured event first, then the echoed text the job log already
        # captures. No popup: the agent relays the warning to the user, and
        # an unattended dialog would block the run forever.
        _lt_agent_event warn "$1"
        if [ -n "$CHECKLIST_RUN" ]; then
            echo -n "WARN: "
        fi
        _msg_unescape "$1"; echo
        return 0
    fi
    # Mirror info(): _msg prints the text itself before showing the dialog,
    # so echoing here too would duplicate the line.
    if [ -n "$CHECKLIST_RUN" ]; then
        echo -n "WARN: "; _msg_unescape "$1"; echo
        return 0
    fi
    if _dialog_can_run; then
        _msg warning "$1"
    else
        _msg_unescape "$1"; echo
    fi
}
error() {
    if _lt_agent_active; then
        # nonfatal semantics: the run continues, but the service records the
        # message in the same warning channel as warn()/zenwrn().
        _lt_agent_event warn "$1"
        _msg_unescape "$1"; echo
        return 1
    fi
    _dialog_can_run || { _msg_unescape "$1"; echo; return 1; }
    _msg error "$1" "Error"
    return 1
}
die() {
    if _lt_agent_active; then
        # fatal(): the run ends here. The structured event carries the
        # message the agent must report, and the echoed line lands in the
        # job log; no popup blocks anything at this point.
        _lt_agent_event error "$1"
        _msg_unescape "$1"; echo
        exit 1
    fi
    _dialog_can_run || { _msg_unescape "$1"; echo; exit 1; }
    _msg error "$1" "Fatal Error"
    exit 1
}

# legacy function calls
sudo_rq() { askpass sudo "$@"; }
zenask() { question "$@"; }
zenwrn() { warn "$@"; }
zeninf() { info "$@"; }
nonfatal() { error "$@"; }
fatal() { die "$@"; }

# Run a host program without the AppImage shim environment.
#
# The LinuxToys AppImage puts quick-sharun's bwrap wrapper at $APPDIR/bin/bwrap
# and prepends $APPDIR/bin to PATH. Flatpak builds that resolve bubblewrap from
# PATH (Solus builds it with -Dsystem_bubblewrap=bwrap) pick that wrapper up
# instead of the host bwrap; the wrapper injects `--setenv PATH <AppImage
# PATH>` into the sandbox, so /app/bin is no longer searched and every
# `flatpak run` dies with "bwrap: execvp <command>: No such file or directory".
# Drop the AppImage mount from PATH and the sharun variables for the call.
# NATIVE packages never set APPDIR/SHARUN_DIR, so this is a no-op there.
_lt_host_exec () {
    local _entry _path="" _xdg_dirs=""
    local -a _parts=() _kept=() _env_args=()

    if [[ -z ${APPDIR:-} && -z ${SHARUN_DIR:-} && -z ${LINUXTOYS_APPIMAGE_DIR:-} &&
          ${XDG_DATA_DIRS:-} != *"/.mount_"* ]]; then
        "$@"
        return $?
    fi

    IFS=: read -r -a _parts <<< "${PATH:-}"
    for _entry in "${_parts[@]}"; do
        [[ -n $_entry ]] || continue
        if [[ -n ${APPDIR:-} ]] &&
            { [[ $_entry == "$APPDIR" ]] || [[ $_entry == "$APPDIR"/* ]]; }; then
            continue
        fi
        if [[ -n ${SHARUN_DIR:-} ]] &&
            { [[ $_entry == "$SHARUN_DIR" ]] || [[ $_entry == "$SHARUN_DIR"/* ]]; }; then
            continue
        fi
        _kept+=("$_entry")
    done
    for _entry in "${_kept[@]}"; do
        _path=${_path:+$_path:}$_entry
    done

    _env_args=(
        env -u APPDIR -u SHARUN_DIR -u ARGV0 -u APPIMAGE -u APPIMAGE_EXTRACT_AND_RUN
        -u LD_LIBRARY_PATH -u LD_PRELOAD -u LD_AUDIT -u PYTHONHOME -u PYTHONPATH
    )
    _xdg_dirs="$(_lt_filter_appimage_dirs "${XDG_DATA_DIRS:-}")"
    if [[ -n $_xdg_dirs ]]; then
        _env_args+=(XDG_DATA_DIRS="$_xdg_dirs")
    else
        _env_args+=(-u XDG_DATA_DIRS)
    fi
    _env_args+=(PATH="$_path")
    "${_env_args[@]}" "$@"
}

# --- Utils ---
_lang_() {
    local lang="${LANG:0:2}"
    local available=" am ar bn cs de el en es fa fi fr he hi id it ja ko ms nl pl pt ru sv sw ta th tl tr uk ur vi zh bg bs da hr hu is no sk sl sr nb az lv ga ne my sq tg uz hy ka km lo mn ro et lt "

    if [[ "$available" == *" $lang "* ]]; then
        langfile="$lang"
    else
        langfile="en"
    fi
    source "$SCRIPT_DIR/libs/lang/$langfile.lib"
}
_lang_

# runner navigation lock control
# The terminal runner exports LINUXTOYS_RUNNER_STATE when it can honor locks.
# Locks are reference-counted so nested package helpers cannot unlock each other.
# The first lock of a run also lazily performs the CachyOS mirror preflight:
# only runs that actually enter a native package transaction pay for it. Raw
# manager calls bypass the helpers entirely, and the launcher arms the
# preflight for those scripts through the preamble instead. Backends that
# never consult the distro repositories (snapd, Homebrew, Flatpak bundle
# files, make builds) ask for an *external* transaction lock and skip the
# preflight; removals skip it for the same offline-capability reason.
runner_lock() {
    local reason="${1:-operation}"
    # ${2-default} (no colon): an explicitly empty message suppresses the echo.
    local message="${2-Starting package transaction...}"

    # Every native transaction passes through here before touching the package
    # manager, so this is the single lazy preflight point. Removals need no
    # repository access and must survive offline; the preflight itself takes
    # this lock recursively. LINUXTOYS_REQUIRE_CACHYOS_MIRRORS=0 marks
    # Flatpak/Snap entries that may continue without a completed ranking.
    if [[ "$reason" != "CachyOS mirror refresh" && "$reason" != *removal*
          && "$reason" != *external*
          && -z "${LINUXTOYS_MIRROR_PREFLIGHT_DONE:-}" ]]; then
        LINUXTOYS_MIRROR_PREFLIGHT_DONE=1
        _linuxtoys_prepare_session
        local _prep_status=$?
        if (( _prep_status != 0 )); then
            if [[ ${LINUXTOYS_REQUIRE_CACHYOS_MIRRORS:-1} != 0 ]]; then
                exit "$_prep_status"
            fi
            echo "Continuing without CachyOS mirror refresh."
        fi
    fi

    [[ -n "${LINUXTOYS_RUNNER_STATE:-}" ]] || return 0

    LINUXTOYS_RUNNER_LOCK_DEPTH=$(( ${LINUXTOYS_RUNNER_LOCK_DEPTH:-0} + 1 ))
    export LINUXTOYS_RUNNER_LOCK_DEPTH

    if (( LINUXTOYS_RUNNER_LOCK_DEPTH == 1 )); then
        printf '%s\n' "$reason" > "$LINUXTOYS_RUNNER_STATE" 2>/dev/null || true
        if [[ -n "$message" ]]; then
            echo "$message"
        fi
    fi
}

runner_unlock() {
    [[ -n "${LINUXTOYS_RUNNER_STATE:-}" ]] || return 0

    local depth=${LINUXTOYS_RUNNER_LOCK_DEPTH:-0}
    (( depth > 0 )) || return 0
    depth=$(( depth - 1 ))
    LINUXTOYS_RUNNER_LOCK_DEPTH=$depth
    export LINUXTOYS_RUNNER_LOCK_DEPTH

    if (( depth == 0 )); then
        : > "$LINUXTOYS_RUNNER_STATE" 2>/dev/null || true
    fi
}

# transaction map control
init_transmap() {
    [ -n "$TRANSMAP_PATH" ] && return 0
    TRANSMAP_CALL="1" && prep_tmp
    unset TRANSMAP_CALL
    { [ -d "$TEMPDIR" ] && {
        { [ -n "$TRANSMAP_PATH" ] || TRANSMAP_PATH="$TEMPDIR/transmap"; }
        { [ -f "$TRANSMAP_PATH" ] || { : > "$TRANSMAP_PATH" && chmod 600 "$TRANSMAP_PATH"; } }
    } } || die "Failed to create transaction map"
}
_append_transmap() {
    init_transmap
    echo "$1" >> "$TRANSMAP_PATH" 2>/dev/null
}

# Expose pkg_fromrelease-managed repository applications from the Action Registry.
git_app_versions() {
    local exports
    exports=$(python3 "$SCRIPT_DIR/app/registry_utils.py" --export-git-releases) || {
        GIT_APPS=()
        return 1
    }
    eval "$exports"
}

# Expose AppImage release applications tracked from the Action Registry. Mirrors
# git_app_versions: APPIMAGE_APPS holds tracked app ids, and each app exposes
# APPIMAGE_<SAFE_ID>_VERSION / APPIMAGE_<SAFE_ID>_REPO where SAFE_ID is the app
# id with non-identifier characters folded to underscores.
appimage_app_versions() {
    local exports
    exports=$(python3 "$SCRIPT_DIR/app/registry_utils.py" --export-appimage-releases) || {
        APPIMAGE_APPS=()
        return 1
    }
    eval "$exports"
}

# Expose the Debian-stable FUSE 2 package-file install tracked from the Action
# Registry. Mirrors git_app_versions/appimage_app_versions: at most one record
# exists per host (the installed build's provenance marker, written by
# _pkg_debian_stable_fuse2); FUSE2_DEB_VERSION stays unset when none does.
fuse2_deb_versions() {
    local exports
    exports=$(python3 "$SCRIPT_DIR/app/registry_utils.py" --export-fuse2-deb) || {
        FUSE2_DEB_VERSION=""
        return 1
    }
    eval "$exports"
}

# Flatpak component IDs are reverse-DNS names: at least three dot-separated
# labels (e.g. it.mijorus.gearlever, org.gnome.Calculator). Native AppStream
# IDs usually carry a .desktop suffix, and display names passed to
# call_script contain spaces or slashes. Only a Flatpak ID pattern can justify
# bootstrapping Flatpak support during AppStream resolution.
_appstream_target_is_flatpak_id () {
    local id="$1"
    [[ -z "$id" ]] && return 1
    [[ "$id" == *.desktop || "$id" == *.Desktop ]] && return 1
    [[ "$id" == *" "* || "$id" == */* ]] && return 1
    [[ "$id" =~ ^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+){2,}$ ]]
}

# Materialize a Nix package target for call_script. Prints the same four-line
# record as the AppStream resolver: path, display name, appstream id, source.
_call_script_materialize_nix() {
    python3 "$SCRIPT_DIR/app/library_loader.py" --materialize-nix "$1"
}

# script calling -- used for scripts to call other scripts from the app.
call_script () {
    local script_name="$1"
    [[ -z "$script_name" ]] && die "call_script: script name not provided"
    [[ -z "$CACHE_DIR" ]] && die "call_script: CACHE_DIR environment variable not set"

    script_name="${script_name%.sh}"
    local script_file="${script_name}.sh"
    local found_script=""
    local script_display_name=""
    local script_registry_name=""
    local script_registry_disabled=""
    local repo_app_id=""
    local repo_url=""

    found_script=$(find "$CACHE_DIR" -maxdepth 3 -type f \
        -name "$script_file" 2>/dev/null | head -n1)

    if [[ -n "$found_script" && -f "$found_script" ]]; then
        python3 "$SCRIPT_DIR/app/compat.py" --check-script "$found_script" || {
            echo "'$script_name' is not compatible with this host, skipping. This is not an error."
            return 2
        }

        script_display_name=$(
            sed -n 's/^# name:[[:space:]]*//p' "$found_script" |
            head -n1
        )
        [[ -n "$script_display_name" ]] || script_display_name="$script_name"

        script_registry_disabled=$(
            sed -n 's/^# registry:[[:space:]]*//p' "$found_script" |
            head -n1 |
            tr '[:upper:]' '[:lower:]'
        )

        # Preserve pretty names for ordinary scripts, but use the internal file ID
        # when the # name header is a localization key.
        if python3 - "$script_display_name" <<'PY' >/dev/null 2>&1
import os
import sys
sys.path.insert(0, os.environ["SCRIPT_DIR"])
from app.lang_utils import load_translations
key = sys.argv[1]
translations = load_translations()
sys.exit(0 if translations.get(key, key) != key else 1)
PY
        then
            script_registry_name="$script_name"
        else
            script_registry_name="$script_display_name"
        fi
    elif [[ "$script_name" == nix:* ]]; then
        # Explicit Nix subsystem target: nixpkgs packages have no catalog
        # script, so resolve them before the AppStream fallback. The generated
        # script queues the package and applies it through the normal
        # declarative Nix path, which records the removable Nix transaction.
        local -a nix_selection=()
        local nix_output
        nix_output=$(_call_script_materialize_nix "$script_name")
        local nix_status=$?
        [[ -n "$nix_output" ]] && mapfile -t nix_selection <<< "$nix_output"

        if [[ $nix_status -ne 0 || ${#nix_selection[@]} -ne 4 ]]; then
            die "call_script: Nix package '$script_name' is not available on this host"
        fi

        found_script="${nix_selection[0]}"
        script_display_name="${nix_selection[1]}"
        script_registry_name="$script_display_name"
        # The generated Nix install script records its own `Nix: <attr>`
        # transaction; a script-level transmap entry would duplicate it.
        script_registry_disabled="no"
    else
        # Physical script not found: resolve a compatible repository-list entry
        # through its normalized repo_app_id (e.g. PRISM_LAUNCHER).
        # Command substitution (not mapfile over process substitution) so the
        # resolver's exit status is actually captured: PIPESTATUS cannot see a
        # process substitution, and the resolver reports a distinct status for
        # "declared but not installable on this host".
        local -a repo_selection=()
        local repo_output
        repo_output=$(python3 "$SCRIPT_DIR/app/library_loader.py" --materialize-repo "$script_name")
        local resolve_status=$?
        [[ -n "$repo_output" ]] && mapfile -t repo_selection <<< "$repo_output"

        if [[ $resolve_status -eq 4 ]]; then
            # The repository listing declares this app, but not for this host.
            # Skip exactly like an incompatible physical script instead of
            # reporting "not found" (or consulting the AppStream resolver).
            echo "'$script_name' is not compatible with this host, skipping. This is not an error."
            return 2
        fi

        if [[ $resolve_status -eq 0 && ${#repo_selection[@]} -eq 3 ]]; then
            found_script="${repo_selection[0]}"
            script_display_name="${repo_selection[1]}"
            repo_url="${repo_selection[2]}"
            repo_app_id="${script_name^^}"
            script_registry_name="$script_display_name"
        else
            # Repository-list resolution failed. AppStream is the final resolver;
            # it accepts a stable component ID or an exact display/canonical name.
            local -a appstream_selection=()
            local appstream_output
            appstream_output=$(python3 "$SCRIPT_DIR/app/library_loader.py" --materialize-appstream "$script_name")
            local appstream_status=$?
            [[ -n "$appstream_output" ]] && mapfile -t appstream_selection <<< "$appstream_output"

            if [[ $appstream_status -ne 0 || ${#appstream_selection[@]} -ne 4 ]]; then
                # Flatpak-backed AppStream IDs cannot resolve while Flatpak or
                # its Flathub remote is unavailable: the catalog has no Flathub
                # component to index. Bootstrap Flathub support once (the same
                # preparation pkg_flat performs) and retry. The Python resolver
                # refreshes the AppStream catalog after the source universe
                # changed, including Flathub's local AppStream database.
                # Flatpak is systemd-only, so the bootstrap runs only when the
                # target itself looks like a Flatpak component ID; native and
                # other sources never trigger a Flatpak installation.
                if _appstream_target_is_flatpak_id "$script_name" &&
                   { ! command -v flatpak &>/dev/null ||
                     ! flatpak remote-list 2>/dev/null | grep -q flathub; }; then
                    call_script flathub || die "call_script: Failed to prepare Flathub support for '$script_name'"
                    appstream_output=$(python3 "$SCRIPT_DIR/app/library_loader.py" --materialize-appstream "$script_name")
                    appstream_status=$?
                    appstream_selection=()
                    [[ -n "$appstream_output" ]] && mapfile -t appstream_selection <<< "$appstream_output"
                fi
            fi

            if [[ $appstream_status -ne 0 || ${#appstream_selection[@]} -ne 4 ]]; then
                # The Nix subsystem is the last resolver: a name AppStream does
                # not catalog can still be a nixpkgs attribute or display name
                # once the host snapshot is warm.
                local -a nix_selection=()
                local nix_output
                nix_output=$(_call_script_materialize_nix "$script_name")
                local nix_status=$?
                [[ -n "$nix_output" ]] && mapfile -t nix_selection <<< "$nix_output"

                if [[ $nix_status -ne 0 || ${#nix_selection[@]} -ne 4 ]]; then
                    die "call_script: Script, repository app, AppStream app or Nix package '$script_name' not found"
                fi

                found_script="${nix_selection[0]}"
                script_display_name="${nix_selection[1]}"
                script_registry_name="$script_display_name"
                script_registry_disabled="no"
            else
                found_script="${appstream_selection[0]}"
                script_display_name="${appstream_selection[1]}"
                script_registry_name="$script_display_name"
                # Nix AppStream rows materialize into the generated Nix
                # install wrapper; the subsystem records the removable
                # `Nix: <attr>` transaction itself.
                if [[ "${appstream_selection[3]}" == "nix" ]]; then
                    script_registry_disabled="no"
                fi
            fi
        fi
    fi

    [[ -n "$script_registry_name" ]] || script_registry_name="$script_display_name"

    shift

    # Keep track of the caller's transaction.
    local parent_transmap="$TRANSMAP_PATH"

    # Create an independent transaction for the called script.
    local child_transmap
    child_transmap=$(mktemp "/tmp/linuxtoys-called-XXXXXX.transmap") ||
        die "call_script: Failed to create child transmap"

    (
        export CALLED_SCRIPT=1
        export TRANSMAP_PATH="$child_transmap"
        if [[ -n "$repo_app_id" ]]; then
            export LINUXTOYS_REPO_APP_ID="$repo_app_id"
            export LINUXTOYS_REPO_URL="$repo_url"
        fi

        python3 "$SCRIPT_DIR/app/library_loader.py" "$found_script" "$@"
    )
    local status=$?

    if [[ $status -eq 0 ]]; then
        # Commit the called script's transaction independently, unless the
        # script opted out of registry tracking via `# registry: no`.
        if [[ -s "$child_transmap" ]]; then
            if [[ "$script_registry_disabled" != "no" ]]; then
                python3 "$SCRIPT_DIR/app/term_registry.py" \
                    save "$script_registry_name" "$child_transmap" ||
                    die "Failed to save transaction for $script_display_name"
            fi
            _append_transmap "called $script_registry_name"
        fi
        rm -f "$child_transmap"
        return 0
    fi

    # Failed child: merge its changes into the caller's transaction,
    # allowing the normal top-level auto-revert to undo them.
    if [[ -s "$child_transmap" ]]; then
        if [[ -n "$parent_transmap" ]]; then
            cat "$child_transmap" >> "$parent_transmap"
        else
            init_transmap
            cat "$child_transmap" >> "$TRANSMAP_PATH"
        fi
    fi

    rm -f "$child_transmap"
    return "$status"
}

run_list_hook() {
    local hook="$1"
    local path=""

    : "${arch_preflight_hook_failed:=Hook architecture preflight failed}"
    path=$(python3 "$SCRIPT_DIR/app/architecture_cli.py" hook "$SCRIPT_DIR" "${CACHE_DIR:-}" "$hook") || die "$arch_preflight_hook_failed"
    source "$path"
}

# Refresh pacman's databases for the CachyOS mirror preflight.
# The package library is loaded on demand because the preamble preflight also
# serves scripts that never call a pkg_* helper (repos/multilib.sh drives pacman
# itself), and its shared transaction is what makes a refresh safe: a live
# /var/lib/pacman/db.lck holder is waited out and a diagnosed lock refusal is
# retried, where the bare call this replaced aborted the whole mirror refresh
# with "unable to lock database" as soon as another transaction (a second
# runner, the update service, a terminal session) held the lock. The bare form
# stays only as the floor when the library is missing from the installation.
_cachyos_sync_databases () {
    if ! declare -F pacman_transaction >/dev/null 2>&1 &&
        [[ -r ${SCRIPT_DIR:-}/libs/packages.bash ]]; then
        source "$SCRIPT_DIR/libs/packages.bash" >/dev/null 2>&1 || true
    fi
    if declare -F pacman_transaction >/dev/null 2>&1; then
        pacman_transaction sudo_ pacman -Sy --noconfirm
    else
        sudo_ pacman -Sy --noconfirm
    fi
}

# Run before user-triggered script code, through the canonical script preamble.
# A private directory is shared by all runners in this application session.
_linuxtoys_prepare_session() (
    [[ -r /etc/os-release ]] || return 0
    source /etc/os-release
    [[ ${ID:-} == cachyos ]] || return 0
    [[ -n ${LINUXTOYS_EXECUTION_SESSION_DIR:-} ]] || return 0

    local session_dir="$LINUXTOYS_EXECUTION_SESSION_DIR"
    local mirror_status=1
    # Hold the lock until ranking finishes, so parallel runners wait for the
    # first result rather than starting installations with an unfinished list.
    exec 9>"$session_dir/cachyos-mirrors.lock" || return 1
    flock -x 9 || return 1
    # Only a completed successful refresh is cached. A failed attempt remains
    # retryable on the next operation, without restarting LinuxToys.
    if [[ -f "$session_dir/cachyos-mirrors.status" ]] &&
       [[ $(cat "$session_dir/cachyos-mirrors.status" 2>/dev/null) == 0 ]]; then
        return 0
    fi

    echo "Rating CachyOS mirrors. Please wait..."
    # The rating itself already reports on the terminal; suppress the generic
    # transaction message so a mirror refresh is never announced as one.
    runner_lock "CachyOS mirror refresh" ""
    # cachyos-rate-mirrors and pacman are chatty; keep their output out of the
    # terminal viewer unless the operation fails (then show it for diagnosis).
    local rating_log
    rating_log=$(mktemp "$session_dir/cachyos-rating.XXXXXX") || rating_log=/dev/null
    if { sudo_ cachyos-rate-mirrors &&
         _cachyos_sync_databases; } >"$rating_log" 2>&1; then
        # Cache success only after both mirror rating and database refresh.
        [[ "$rating_log" == /dev/null ]] || rm -f -- "$rating_log"
        printf '0\n' > "$session_dir/cachyos-mirrors.status"
        mirror_status=0
    else
        mirror_status=$?
        rm -f -- "$session_dir/cachyos-mirrors.status"
        printf 'CachyOS mirror rating or package database synchronization failed (status %d). Output follows:\n' "$mirror_status" >&2
        cat "$rating_log" >&2
        # The standby already waited out every live holder (status 124 is its
        # timeout), so a database lock still present and held by nobody appears
        # stale. Name the recovery: pacman's own hint only prints when it gets
        # to start, which a timed-out standby never reaches.
        if declare -F _pacman_lock_actively_held >/dev/null 2>&1 &&
           { [[ "$mirror_status" -eq 124 ]] || _pkg_lock_refused pacman "$rating_log"; } &&
           [[ -e /var/lib/pacman/db.lck ]] &&
           ! _pacman_busy_manager >/dev/null 2>&1 &&
           ! _pacman_lock_actively_held; then
            printf 'Stale pacman database lock: /var/lib/pacman/db.lck is present but no running package manager holds it. If no package operation is running, remove it with "sudo rm /var/lib/pacman/db.lck".\n' >&2
        fi
        local _signature_failed=0 _signature_msg
        if declare -F _pkg_signature_invalid >/dev/null 2>&1; then
            _pkg_signature_invalid "$rating_log" && _signature_failed=1
        elif grep -Eqi 'signature from .* is invalid|invalid signature' "$rating_log" 2>/dev/null; then
            _signature_failed=1
        fi
        if (( _signature_failed )); then
            _signature_msg='CachyOS package database signature verification failed. This usually means a mirror served an outdated database or the keyring needs refreshing. Manual intervention is required.

Close other package managers, open a terminal, and run:

    sudo cachyos-rate-mirrors
    sudo pacman -Syy

If the error persists, refresh the keyring and clear the cached databases:

    sudo pacman-key --populate archlinux cachyos
    sudo pacman-key --refresh-keys
    sudo rm -f /var/lib/pacman/sync/*.db*
    sudo pacman -Syy

CachyOS package database signature is invalid. Run "sudo cachyos-rate-mirrors && sudo pacman -Syy" in a terminal, then try again.'
            if declare -p PKG_GUARD_CACHYOS_SIGNATURE_FAIL >/dev/null 2>&1 &&
               [[ -n "${PKG_GUARD_CACHYOS_SIGNATURE_FAIL:-}" ]]; then
                _signature_msg="$PKG_GUARD_CACHYOS_SIGNATURE_FAIL"
            fi
            printf '%s\n' "$_signature_msg" >&2
        fi
        [[ "$rating_log" == /dev/null ]] || rm -f -- "$rating_log"
    fi
    runner_unlock
    return "$mirror_status"
)

# --- Once-per-boot silent clock enforcement ---
# This file is sourced by every launch path (GUI, CLI, checklist batches,
# revert dialogs, root services), which is exactly "app launch" from the
# shell layer; the boot-scoped stamp makes all but the first run of a boot
# no-ops. Skewed clocks would fail Debian 13+/Ubuntu 25.10+ sqv signature
# verification ('Not live until') downstream. Corrections prefer the system's
# NTP service and fall back to an HTTP Date step; runs that would need a
# privilege prompt are stamped "pending" and finished right after the first
# successful authorization through askpass's timefix_afterauth hook.
timefix_bootguard || true

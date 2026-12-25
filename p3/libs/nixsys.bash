#!/usr/bin/env bash
# Nix subsystem helpers for LinuxToys.
#
# Packages are never installed with nix-env. LinuxToys owns one declarative
# module per backend (home-manager and the NixOS system configuration) and
# rebuilds only when the user applies queued operations. nix-env is used only
# to list, switch or delete recorded generation links.

NIX_TOYS_BEGIN="# BEGIN LinuxToys managed packages"
NIX_TOYS_END="# END LinuxToys managed packages"
_NIX_GPU_SETUP_ATTEMPTED=0
_NIX_OFFLOAD_REQUIRED=0
_NIX_OFFLOAD_INSTALL=""
_NIX_OFFLOAD_CARD=""
_NIX_HM_NIX_CONF_BACKUP=""
_NIX_JQ_READY=0

# Nix tools normally arrive through the shell profile, but the GUI may be
# started from a desktop launcher whose PATH has neither the default profile
# nor the user profile. Home Manager's own wrapper calls nix-build (and other
# Nix commands) by name, so running it with only the absolute home-manager
# path made every switch fail with "nix-build: command not found" on hosts
# such as Solus. Put every existing Nix bin directory on PATH once; callers
# that resolve a binary through an absolute fallback therefore still give the
# child the matching environment.
_nix_path_prepend() {
    local directory
    for directory in \
        "$HOME/.nix-profile/bin" \
        "$HOME/.local/state/nix/profile/bin" \
        "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/profile/bin" \
        "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/home-manager/bin" \
        "/nix/var/nix/profiles/default/bin" \
        "/run/current-system/sw/bin"; do
        [ -d "$directory" ] || continue
        case ":$PATH:" in
            *":$directory:"*) ;;
            *) PATH="$directory:$PATH" ;;
        esac
    done
    export PATH
}

# Host tools invoked by the elevated helpers must be visible through the
# system PATH sudo uses. A command that only exists in a user/Nix profile is
# not enough for an elevated script, so treat it as missing and install the
# distribution package.
_nix_system_tool_path() {
    local tool="$1" directory path
    for directory in \
        /usr/local/sbin /usr/local/bin /usr/sbin /usr/bin /sbin /bin \
        /run/current-system/sw/bin; do
        if [ -x "$directory/$tool" ]; then
            printf '%s\n' "$directory/$tool"
            return 0
        fi
    done
    # A manager may install into another system-wide prefix; only accept a
    # resolved path outside the user's home and the Nix store profiles.
    path=$(command -v "$tool" 2>/dev/null) || return 1
    case "$path" in
        /*) ;;
        *) return 1 ;;
    esac
    case "$path" in
        /home/*|"$HOME"/*|/nix/*|/root/.nix-profile/*|/root/.local/state/*)
            return 1
            ;;
    esac
    printf '%s\n' "$path"
    return 0
}

_nix_system_tool_available() {
    _nix_system_tool_path "$1" >/dev/null
}

_nix_bin() {
    _nix_path_prepend
    command -v nix 2>/dev/null || {
        for candidate in /nix/var/nix/profiles/default/bin/nix \
            "$HOME/.nix-profile/bin/nix" \
            "$HOME/.local/state/nix/profile/bin/nix" \
            "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/profile/bin/nix"; do
            [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
        done
    }
}

_nix_state_dir() {
    printf '%s\n' "${XDG_CACHE_HOME:-$HOME/.cache}/linuxtoys/nix"
}

# Durable state (survives cache cleanup): the resolved configuration paths and
# the NVIDIA runfile hash pinned for the current host driver version.
_nix_durable_dir() {
    printf '%s\n' "${XDG_STATE_HOME:-$HOME/.local/state}/linuxtoys/nix"
}

# Resolve the active Home Manager/NixOS paths once per shell process. The
# Python resolver is the single authority: it checks explicit overrides, the
# durable path record, conventional locations and (when needed) a bounded
# discovery pass. Keeping it in Python prevents the app and the generated
# terminal scripts from disagreeing about which configuration is active.
_nix_paths_script() {
    local base="${SCRIPT_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)}"
    printf '%s\n' "${base}/app/nix_paths.py"
}

_nix_load_active_paths() {
    [ "${_NIX_ACTIVE_PATHS_READY:-0}" = "1" ] && return 0
    _NIX_ACTIVE_PATHS_READY=1
    local script output
    script=$(_nix_paths_script) || return 0
    [ -r "$script" ] || return 0
    command -v python3 >/dev/null 2>&1 || return 0
    if output=$(python3 "$script" shell 2>/dev/null); then
        [ -n "$output" ] && eval "$output"
    fi
    return 0
}

_nix_hm_paths_resolved() {
    _nix_load_active_paths
    [ -n "${_NIX_ACTIVE_HOME_SOURCE:-}" ] || return 0
    [ "${_NIX_ACTIVE_HOME_RESOLVED:-0}" = "1" ]
}

_nix_system_paths_resolved() {
    _nix_load_active_paths
    [ -n "${_NIX_ACTIVE_SYSTEM_SOURCE:-}" ] || return 0
    [ "${_NIX_ACTIVE_SYSTEM_RESOLVED:-0}" = "1" ]
}

_nix_paths_error() {
    local scope="$1" script message
    script=$(_nix_paths_script) || return 0
    [ -r "$script" ] || return 0
    command -v python3 >/dev/null 2>&1 || return 0
    message=$(python3 "$script" message "$scope" 2>/dev/null) || return 0
    [ -n "$message" ] && printf '%s\n' "$message" >&2
}

_nix_hm_flake_active() {
    _nix_load_active_paths
    if [ -n "${_NIX_ACTIVE_HOME_SOURCE:-}" ]; then
        [ "${_NIX_ACTIVE_HOME_FLAKE:-0}" = "1" ]
    else
        [ -f "$(_nix_hm_dir)/flake.nix" ]
    fi
}

_nix_system_flake_active() {
    _nix_load_active_paths
    if [ -n "${_NIX_ACTIVE_SYSTEM_SOURCE:-}" ]; then
        [ "${_NIX_ACTIVE_SYSTEM_FLAKE:-0}" = "1" ]
    else
        [ -f "$(_nix_system_dir)/flake.nix" ]
    fi
}

_nix_reload_active_paths() {
    _NIX_ACTIVE_PATHS_READY=0
    unset _NIX_ACTIVE_HOME_DIR _NIX_ACTIVE_HOME_CONFIG _NIX_ACTIVE_HOME_MODULE
    unset _NIX_ACTIVE_HOME_FLAKE _NIX_ACTIVE_HOME_RESOLVED _NIX_ACTIVE_HOME_SOURCE
    unset _NIX_ACTIVE_SYSTEM_DIR _NIX_ACTIVE_SYSTEM_CONFIG _NIX_ACTIVE_SYSTEM_MODULE
    unset _NIX_ACTIVE_SYSTEM_FLAKE _NIX_ACTIVE_SYSTEM_RESOLVED _NIX_ACTIVE_SYSTEM_SOURCE
    _nix_load_active_paths
}

_nix_record_generated_flake() {
    local scope="$1" directory="$2" config="$3" module="$4" script
    script=$(_nix_paths_script) || return 0
    [ -r "$script" ] || return 0
    command -v python3 >/dev/null 2>&1 || return 0
    python3 "$script" record-flake "$scope" "$directory" "$config" "$module" \
        >/dev/null 2>&1 || true
    _nix_reload_active_paths
}

_nix_app_script() {
    local name="$1" base
    base="${SCRIPT_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)}"
    printf '%s\n' "${base}/app/${name}"
}

# Git-backed history for the Nix files LinuxToys writes. The legacy one-shot
# .bak is only kept as a degraded fallback when Git history is unavailable.
_NIX_GIT_TX_ACTIVE=0
_NIX_GIT_TX_LABEL=""
_NIX_GIT_TX_ID=""
_NIX_GIT_TX_ENTRIES=()
_NIX_GIT_WARNED=0

_nix_git_supported() {
    command -v git >/dev/null 2>&1 \
        && command -v python3 >/dev/null 2>&1 \
        && command -v jq >/dev/null 2>&1
}

_nix_git_cli() {
    python3 "$(_nix_app_script nix_git_cli.py)" "$@"
}

_nix_git_unavailable() {
    if [ "$_NIX_GIT_WARNED" -eq 0 ]; then
        _NIX_GIT_WARNED=1
        printf 'Warning: Git history for Nix files is unavailable; using a one-shot .bak fallback.\n' >&2
    fi
}

_nix_git_begin() {
    _NIX_GIT_TX_ACTIVE=1
    _NIX_GIT_TX_LABEL="${1:-Nix file update}"
    _NIX_GIT_TX_ID="${_NIX_GIT_TX_ID:-$(date +%s)-$$}"
    _NIX_GIT_TX_ENTRIES=()
}

_nix_git_clear() {
    _NIX_GIT_TX_ACTIVE=0
    _NIX_GIT_TX_LABEL=""
    _NIX_GIT_TX_ID=""
    _NIX_GIT_TX_ENTRIES=()
}

# Commit live user edits before the app writes this file. Returns non-zero when
# Git history is unavailable so _nix_publish_file can fall back.
_nix_git_prepare() {
    local target="$1" label
    [ "${LINUXTOYS_NIX_GIT_INTERNAL:-0}" = "1" ] && return 0
    _nix_git_supported || return 1
    label="${_NIX_GIT_TX_LABEL:-Nix file update}"
    if ! _nix_git_cli prepare --path "$target" --label "$label" >/dev/null 2>&1; then
        _nix_git_unavailable
        return 1
    fi
    return 0
}

# Commit one app-written file and remember the commit for transaction rollback.
_nix_git_record() {
    local target="$1" output repo commit
    [ "${LINUXTOYS_NIX_GIT_INTERNAL:-0}" = "1" ] && return 0
    _nix_git_supported || return 0
    output=$(_nix_git_cli record --path "$target" \
        --label "${_NIX_GIT_TX_LABEL:-Nix file update}" \
        --transaction "${_NIX_GIT_TX_ID:-}" 2>/dev/null) || {
        _nix_git_unavailable
        return 0
    }
    repo=$(printf '%s' "$output" | jq -r '.repo // empty' 2>/dev/null) || repo=""
    commit=$(printf '%s' "$output" | jq -r '.commit // empty' 2>/dev/null) || commit=""
    if [ -n "$repo" ] && [ -n "$commit" ] && [ "$_NIX_GIT_TX_ACTIVE" -eq 1 ]; then
        _NIX_GIT_TX_ENTRIES+=("$repo"$'\t'"$commit")
    fi
    return 0
}

_nix_git_remove_target() {
    local target="$1" directory
    directory=$(dirname -- "$target")
    if [ -w "$directory" ]; then
        rm -f -- "$target"
    else
        declare -F sudo_ >/dev/null 2>&1 || return 1
        sudo_ rm -f -- "$target"
    fi
}

# Publish the files produced by a revert. Internal writes must not enter the
# history a second time.
_nix_git_apply_manifest() {
    local manifest="$1" tmpdir path content delete=0 rc=0
    [ -n "$manifest" ] || return 0
    if ! printf '%s' "$manifest" | jq -e '.changes | type == "array"' \
        >/dev/null 2>&1; then
        printf 'Warning: the Nix history revert did not return a usable file list.\n' >&2
        return 1
    fi
    tmpdir=$(printf '%s' "$manifest" | jq -r '.tmpdir // empty' 2>/dev/null) || tmpdir=""
    while IFS=$'\t' read -r path content delete; do
        [ -n "$path" ] || continue
        if [ "$delete" = "1" ]; then
            _nix_git_remove_target "$path" || rc=1
            continue
        fi
        if [ -z "$content" ] || [ ! -f "$content" ]; then
            printf 'Warning: missing restored content for %s.\n' "$path" >&2
            rc=1
            continue
        fi
        LINUXTOYS_NIX_GIT_INTERNAL=1 \
            _nix_publish_file "$content" "$path" || rc=1
    done < <(printf '%s' "$manifest" | jq -r \
        '.changes[]? | [.path, (.content_path // ""), (if .delete then "1" else "0" end)] | @tsv' \
        2>/dev/null)
    [ -n "$tmpdir" ] && rm -rf -- "$tmpdir"
    return "$rc"
}

# Revert all app commits recorded in the current transaction, newest first.
# Each revert is a user-preserving three-way merge.
_nix_git_rollback() {
    local entry repo commit manifest rc=0 index
    if ((${#_NIX_GIT_TX_ENTRIES[@]} == 0)); then
        _nix_git_clear
        return 0
    fi
    for (( index = ${#_NIX_GIT_TX_ENTRIES[@]} - 1; index >= 0; index-- )); do
        entry=${_NIX_GIT_TX_ENTRIES[index]}
        IFS=$'\t' read -r repo commit <<<"$entry"
        [ -n "$repo" ] && [ -n "$commit" ] || continue
        manifest=$(_nix_git_cli revert --repo "$repo" --sha "$commit" \
            --label "${_NIX_GIT_TX_LABEL:-Nix file update}" 2>/dev/null) || {
            printf 'Warning: could not revert Nix history commit %s.\n' \
                "${commit:0:12}" >&2
            rc=1
            continue
        }
        _nix_git_apply_manifest "$manifest" || rc=1
    done
    _nix_git_clear
    return "$rc"
}

# Explicit revert entry point for the UI/CLI.
nix_git_revert_commit() {
    local repo="$1" commit="$2" label="${3:-revert Nix change}" manifest
    [ -n "$repo" ] && [ -n "$commit" ] || return 1
    _nix_git_supported || return 2
    manifest=$(_nix_git_cli revert --repo "$repo" --sha "$commit" \
        --label "$label") || return 1
    _nix_git_apply_manifest "$manifest"
}

# Revert every app commit that belongs to one transaction, newest first.
nix_git_revert_transaction() {
    local repo="$1" transaction="$2" label="${3:-revert Nix change}"
    local -a commits
    local commit index output rc=0
    [ -n "$repo" ] && [ -n "$transaction" ] || return 1
    _nix_git_supported || return 2
    output=$(_nix_git_cli transaction-commits --repo "$repo" \
        --transaction "$transaction" 2>/dev/null) || return 1
    mapfile -t commits < <(printf '%s' "$output" | jq -r '.[]? // empty')
    ((${#commits[@]})) || return 0
    for ((index = ${#commits[@]} - 1; index >= 0; index--)); do
        commit=${commits[index]}
        [ -n "$commit" ] || continue
        nix_git_revert_commit "$repo" "$commit" "$label" || rc=1
    done
    return "$rc"
}

nix_git_log() {
    local target="$1" limit="${2:-20}"
    _nix_git_supported || return 2
    _nix_git_cli log --path "$target" --limit "$limit"
}

# The app and the shell must resolve the same queue file. Pending operations
# are durable user data, so the Python resolver owns the path and migrates a
# queue left at the historical cache location; the shell formula is only the
# fallback for an installation without a readable Python helper.
_nix_queue_file() {
    local script output
    if [ -z "${LINUXTOYS_NIX_QUEUE:-}" ]; then
        script=$(_nix_app_script nix_queue_cli.py)
        if command -v python3 >/dev/null 2>&1 && [ -r "$script" ]; then
            if output=$(python3 "$script" path 2>/dev/null) && [ -n "$output" ]; then
                printf '%s\n' "$output"
                return 0
            fi
        fi
    fi
    printf '%s\n' "${LINUXTOYS_NIX_QUEUE:-${XDG_STATE_HOME:-${HOME:-}/.local/state}/linuxtoys/nix/queue.json}"
}

# Recover a damaged queue instead of treating it as empty. Prints the number
# of salvaged operations so the caller can distinguish "nothing pending" from
# "unreadable and unrecoverable".
_nix_queue_repair() {
    local script output
    script=$(_nix_app_script nix_queue_cli.py)
    command -v python3 >/dev/null 2>&1 || return 1
    [ -r "$script" ] || return 1
    output=$(python3 "$script" repair 2>/dev/null) || return 1
    [ -n "$output" ] || return 1
    printf '%s\n' "$output"
}

_nix_queue_repair_needed() {
    local script output
    script=$(_nix_app_script nix_queue_cli.py)
    command -v python3 >/dev/null 2>&1 || return 1
    [ -r "$script" ] || return 1
    output=$(python3 "$script" repair-needed 2>/dev/null) || return 1
    printf '%s\n' "$output"
}

# System features LinuxToys may add to the NixOS module on demand. The marker
# lives in the user cache (like the unfree choice), while the resulting option
# is rendered into the root-owned module on the next rewrite/rebuild.
_nix_feature_marker() {
    printf '%s\n' "$(_nix_state_dir)/feature-$1"
}

_nix_feature_enabled() {
    [ "$(cat "$(_nix_feature_marker "$1")" 2>/dev/null)" = "1" ]
}

_nix_mark_feature() {
    mkdir -p -- "$(_nix_state_dir)" 2>/dev/null || true
    printf '1\n' >"$(_nix_feature_marker "$1")" 2>/dev/null
}

_nix_hm_dir() {
    _nix_load_active_paths
    if [ -n "${LINUXTOYS_NIX_HM_MODULE:-}" ]; then
        dirname -- "$LINUXTOYS_NIX_HM_MODULE"
    elif [ -n "${HOME_MANAGER_CONFIG:-}" ]; then
        if [ -f "$HOME_MANAGER_CONFIG" ]; then
            dirname -- "$(readlink -f -- "$HOME_MANAGER_CONFIG" 2>/dev/null || printf '%s\n' "$HOME_MANAGER_CONFIG")"
        else
            dirname -- "$HOME_MANAGER_CONFIG"
        fi
    elif [ -n "${LINUXTOYS_NIX_HM_DIR:-}" ]; then
        printf '%s\n' "$LINUXTOYS_NIX_HM_DIR"
    elif [ -n "${_NIX_ACTIVE_HOME_DIR:-}" ]; then
        printf '%s\n' "$_NIX_ACTIVE_HOME_DIR"
    else
        printf '%s\n' "${XDG_CONFIG_HOME:-$HOME/.config}/home-manager"
    fi
}

_nix_hm_config_file() {
    _nix_load_active_paths
    if [ -n "${_NIX_ACTIVE_HOME_CONFIG:-}" ] && [ -f "$_NIX_ACTIVE_HOME_CONFIG" ]; then
        printf '%s\n' "$_NIX_ACTIVE_HOME_CONFIG"
    elif [ -n "${HOME_MANAGER_CONFIG:-}" ] && [ -f "$HOME_MANAGER_CONFIG" ]; then
        printf '%s\n' "$HOME_MANAGER_CONFIG"
    elif [ -n "${LINUXTOYS_NIX_HM_DIR:-}" ]; then
        local candidate
        for candidate in "$LINUXTOYS_NIX_HM_DIR/home.nix" \
            "$LINUXTOYS_NIX_HM_DIR/default.nix"; do
            if [ -f "$candidate" ]; then
                printf '%s\n' "$candidate"
                return 0
            fi
        done
    fi
    return 0
}

_nix_hm_module() {
    _nix_load_active_paths
    if [ -n "${LINUXTOYS_NIX_HM_MODULE:-}" ]; then
        printf '%s\n' "$LINUXTOYS_NIX_HM_MODULE"
    elif [ -n "${_NIX_ACTIVE_HOME_MODULE:-}" ]; then
        printf '%s\n' "$_NIX_ACTIVE_HOME_MODULE"
    else
        printf '%s\n' "$(_nix_hm_dir)/linuxtoys.nix"
    fi
}

_nix_system_dir() {
    _nix_load_active_paths
    if [ -n "${LINUXTOYS_NIX_SYSTEM_MODULE:-}" ]; then
        dirname -- "$LINUXTOYS_NIX_SYSTEM_MODULE"
    elif [ -n "${NIXOS_CONFIG:-}" ]; then
        if [ -f "$NIXOS_CONFIG" ]; then
            dirname -- "$(readlink -f -- "$NIXOS_CONFIG" 2>/dev/null || printf '%s\n' "$NIXOS_CONFIG")"
        else
            dirname -- "$NIXOS_CONFIG"
        fi
    elif [ -n "${LINUXTOYS_NIX_SYSTEM_DIR:-}" ]; then
        printf '%s\n' "$LINUXTOYS_NIX_SYSTEM_DIR"
    elif [ -n "${_NIX_ACTIVE_SYSTEM_DIR:-}" ]; then
        printf '%s\n' "$_NIX_ACTIVE_SYSTEM_DIR"
    else
        printf '%s\n' "/etc/nixos"
    fi
}

_nix_system_config_file() {
    _nix_load_active_paths
    if [ -n "${NIXOS_CONFIG:-}" ] && [ -f "$NIXOS_CONFIG" ]; then
        printf '%s\n' "$NIXOS_CONFIG"
    elif [ -n "${_NIX_ACTIVE_SYSTEM_CONFIG:-}" ] && [ -f "$_NIX_ACTIVE_SYSTEM_CONFIG" ]; then
        printf '%s\n' "$_NIX_ACTIVE_SYSTEM_CONFIG"
    elif [ -n "${LINUXTOYS_NIX_SYSTEM_DIR:-}" ] \
        && [ -f "$LINUXTOYS_NIX_SYSTEM_DIR/configuration.nix" ]; then
        printf '%s\n' "$LINUXTOYS_NIX_SYSTEM_DIR/configuration.nix"
    fi
    return 0
}

_nix_system_module() {
    _nix_load_active_paths
    if [ -n "${LINUXTOYS_NIX_SYSTEM_MODULE:-}" ]; then
        printf '%s\n' "$LINUXTOYS_NIX_SYSTEM_MODULE"
    elif [ -n "${_NIX_ACTIVE_SYSTEM_MODULE:-}" ]; then
        printf '%s\n' "$_NIX_ACTIVE_SYSTEM_MODULE"
    else
        printf '%s\n' "$(_nix_system_dir)/linuxtoys.nix"
    fi
}

_nix_module_for_scope() {
    case "$1" in
        system) _nix_system_module ;;
        *) _nix_hm_module ;;
    esac
}

_nix_valid_attr() {
    [[ "$1" =~ ^[A-Za-z_][A-Za-z0-9_\'-]*$ ]]
}

_nix_hm_bin() {
    _nix_path_prepend
    command -v home-manager 2>/dev/null || {
        for candidate in "$HOME/.nix-profile/bin/home-manager" \
            "$HOME/.local/state/nix/profile/bin/home-manager" \
            "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/profile/bin/home-manager" \
            "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/home-manager/bin/home-manager" \
            "/nix/var/nix/profiles/per-user/${USER:-$(id -un)}/profile/bin/home-manager" \
            "/nix/var/nix/profiles/default/bin/home-manager" \
            "/run/current-system/sw/bin/home-manager"; do
            [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
        done
    }
}

# Home Manager's classic (-f) mode evaluates its own `import <nixpkgs>`.
# LinuxToys installs Home Manager from the nixpkgs flake, which does not create
# the nixpkgs channel that lookup normally comes from, so a host without a
# pre-existing channel aborts with "file 'nixpkgs' was not found in the Nix
# search path". Resolve the search path entry for the switch: keep a channel
# the user already configured, otherwise use the registered nixpkgs flake.
_nix_nixpkgs_path() {
    local bin path
    bin=$(_nix_bin) || return 1
    if path=$("$bin" --extra-experimental-features "nix-command flakes" \
        eval --raw --impure --expr '<nixpkgs>' 2>/dev/null) \
        && [ -n "$path" ] && [ -d "$path" ]; then
        printf '%s\n' "$path"
        return 0
    fi
    path=$("$bin" --extra-experimental-features "nix-command flakes" \
        eval --raw --impure \
        --expr '(builtins.getFlake "nixpkgs").outPath' 2>/dev/null) || return 1
    [ -n "$path" ] && [ -d "$path" ] || return 1
    printf '%s\n' "$path"
}

_nix_env_bin() {
    _nix_path_prepend
    command -v nix-env 2>/dev/null || {
        local nix candidate
        nix=$(_nix_bin) || return 1
        candidate="$(dirname -- "$nix")/nix-env"
        [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
        for candidate in "$HOME/.nix-profile/bin/nix-env" \
            "$HOME/.local/state/nix/profile/bin/nix-env" \
            "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/profile/bin/nix-env" \
            "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/home-manager/bin/nix-env" \
            "/nix/var/nix/profiles/per-user/${USER:-$(id -un)}/profile/bin/nix-env" \
            "/nix/var/nix/profiles/default/bin/nix-env" \
            "/run/current-system/sw/bin/nix-env"; do
            [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
        done
    }
}

# System generations are switched/deleted through sudo; prefer a binary inside
# the system profile so a home-profile Nix remains reachable as root.
_nix_system_env_bin() {
    local candidate
    for candidate in /run/current-system/sw/bin/nix-env \
        /nix/var/nix/profiles/default/bin/nix-env; do
        [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
    done
    _nix_env_bin
}

# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

nix_available() {
    [ -n "$(_nix_bin)" ]
}

nix_flakes_enabled() {
    local bin output
    bin=$(_nix_bin)
    [ -n "$bin" ] || return 1
    output=$("$bin" config show experimental-features 2>/dev/null) \
        || output=$("$bin" show-config 2>/dev/null | sed -n 's/^experimental-features[[:space:]]*=[[:space:]]*//p')
    output=${output//,/ }
    [[ " $output " == *" flakes "* ]]
}

nix_home_manager_available() {
    [ -n "$(_nix_hm_bin)" ]
}

nix_is_nixos() {
    # The activation marker and the booted profile link together identify a
    # NixOS host (including derivatives with a custom os-release identity).
    # os-release covers NixOS environments without a mounted /run, such as a
    # chroot. Never infer NixOS from the resolved system directory or from
    # /etc/nixos/configuration.nix: on another distribution those can belong to
    # a staged/cross-install configuration, and the active path can even live
    # below the user's home.
    if [ -e /etc/NIXOS ] && [ -L /run/current-system ]; then
        return 0
    fi
    local id="" id_like=""
    if [ -r /etc/os-release ]; then
        id=$(sed -n 's/^ID=//p' /etc/os-release | head -n1 | tr -d '"' | tr '[:upper:]' '[:lower:]')
        id_like=$(sed -n 's/^ID_LIKE=//p' /etc/os-release | head -n1 | tr -d '"' | tr '[:upper:]' '[:lower:]')
    fi
    case "$id" in
        nixos|nixos-*) return 0 ;;
    esac
    case " $id_like " in
        *" nixos "*) return 0 ;;
    esac
    return 1
}

nix_system_available() {
    nix_is_nixos
}

# ---------------------------------------------------------------------------
# Nix daemon access
# ---------------------------------------------------------------------------

# Resolve the local daemon socket for the configured store. NIX_REMOTE can
# point at a remote or alternative store, in which case the local socket is
# irrelevant and no diagnostic is needed.
_nix_daemon_socket_path() {
    local remote="${NIX_REMOTE:-}"
    case "$remote" in
        unix://*) printf '%s\n' "${remote#unix://}" ;;
        ""|auto|daemon)
            printf '%s\n' "${NIX_DAEMON_SOCKET_PATH:-/nix/var/nix/daemon-socket/socket}"
            ;;
        *) return 1 ;;
    esac
}

# Nix's "auto" store chooses the local store when its state directory is
# readable and writable by the invoking user (single-user installs). The
# root-owned state directory of a multi-user package install does not qualify.
_nix_local_store_usable() {
    local state="${NIX_STATE_DIR:-/nix/var/nix}"
    [ -r "$state" ] && [ -w "$state" ]
}

# A distribution package ships the unit but does not necessarily enable it.
# Prefer the service unit; fall back to the socket unit on packages that only
# provide socket activation.
_nix_daemon_unit() {
    local unit
    command -v systemctl >/dev/null 2>&1 || return 1
    for unit in nix-daemon.service nix-daemon.socket; do
        if systemctl cat "$unit" >/dev/null 2>&1; then
            printf '%s\n' "$unit"
            return 0
        fi
    done
    return 1
}

_nix_daemon_wait_socket() {
    local socket="$1" attempt
    for attempt in {1..100}; do
        [ -S "$socket" ] && return 0
        sleep 0.1
    done
    return 1
}

# The Arch/CachyOS nix package installs nix-daemon but leaves it disabled.
# With no daemon socket, Nix's "auto" store falls back to the local store and
# an unprivileged user gets:
#   error: creating directory "/nix/store": Permission denied
# Start the daemon for a multi-user store; a single-user store is writable by
# its owner and works without it. A restricted daemon-socket directory hides
# the socket from this user, so leave that case to the group repair below.
_nix_ensure_daemon_running() {
    local socket unit state directory
    [ "${_NIX_DAEMON_RUNNING_OK:-0}" = "1" ] && return 0
    [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ] && return 0
    socket=$(_nix_daemon_socket_path) || return 0
    [ -S "$socket" ] && {
        _NIX_DAEMON_RUNNING_OK=1
        return 0
    }
    directory=$(dirname -- "$socket")
    if [ -d "$directory" ] && [ ! -x "$directory" ]; then
        return 0
    fi
    # An unset/auto NIX_REMOTE uses the local store when the user owns it.
    case "${NIX_REMOTE:-}" in
        ""|auto) _nix_local_store_usable && return 0 ;;
    esac
    state="${NIX_STATE_DIR:-/nix/var/nix}"
    [ -d "$state" ] || return 0
    unit=$(_nix_daemon_unit) || {
        printf 'The Nix daemon is not running and no nix-daemon systemd unit was found.\n' >&2
        printf 'Start the Nix daemon, then run the Nix setup again.\n' >&2
        return 1
    }
    declare -F sudo_ >/dev/null 2>&1 || {
        printf 'Administrator access is required to start the Nix daemon.\n' >&2
        return 1
    }
    printf 'The Nix daemon is not running; starting %s so Nix packages can be managed...\n' "$unit"
    # NixOS generates its own units; enable can be unavailable there even
    # though the unit starts. Fall back to a plain start in that case.
    if ! sudo_ systemctl enable --now "$unit"; then
        sudo_ systemctl start "$unit" || {
            printf 'Could not start %s.\n' "$unit" >&2
            printf 'Start the Nix daemon, then run the Nix setup again.\n' >&2
            return 1
        }
    fi
    if _nix_daemon_wait_socket "$socket"; then
        _NIX_DAEMON_RUNNING_OK=1
        return 0
    fi
    printf 'The Nix daemon did not create %s.\n' "$socket" >&2
    printf 'Start the Nix daemon, then run the Nix setup again.\n' >&2
    return 1
}

# Some distributions package Nix with the daemon socket restricted to a
# dedicated group: Debian/Ubuntu and their derivatives use nix-users with a
# 0770 /nix/var/nix/daemon-socket and a 0660 socket. The package does not add
# the desktop user to that group, so every Nix command fails with:
#   error: getting status of /nix/var/nix/daemon-socket/socket: Permission denied
_nix_daemon_blocked_socket() {
    local socket directory
    case "${NIX_REMOTE:-}" in
        ""|auto) _nix_local_store_usable && return 1 ;;
    esac
    socket=$(_nix_daemon_socket_path) || return 1
    directory=$(dirname -- "$socket")
    # Inspect the directory from its parent: on the restrictive distro layout
    # the user cannot traverse it, which is exactly the failure being handled.
    [ -d "$directory" ] || return 1
    if [ ! -x "$directory" ]; then
        printf '%s\n' "$socket"
        return 0
    fi
    [ -S "$socket" ] || return 1
    [ -w "$socket" ] && return 1
    printf '%s\n' "$socket"
}

# The socket or its parent directory carries the group that limits access.
# A directory the user cannot enter also cannot have its socket stat'ed, so
# the parent is checked as well.
_nix_daemon_socket_group() {
    local socket="$1" group=""
    group=$(stat -c '%G' -- "$socket" 2>/dev/null) || group=""
    if [ -z "$group" ]; then
        group=$(stat -c '%G' -- "$(dirname -- "$socket")" 2>/dev/null) || return 1
    fi
    [ -n "$group" ] || return 1
    printf '%s\n' "$group"
}

# id -nG reads the account database, not the current process's supplementary
# groups, so an earlier usermod is visible here even before a new login.
_nix_user_in_group() {
    local group="$1" user="${USER:-$(id -un)}"
    id -nG "$user" 2>/dev/null | tr ' ' '\n' | grep -qxF -- "$group"
}

# A running shell cannot gain a supplementary group in place, so the script
# must be replaced by one launched through sg(1). Called only with one of the
# Nix-specific groups below, never with an arbitrary privileged group.
_nix_reexec_with_group() {
    local group="$1" script bash_bin
    [ "${_NIX_DAEMON_SG_REEXEC:-0}" = "1" ] && return 1
    # Never replace a process that already holds the Nix queue lock: the
    # descriptor survives exec and the restarted pass would wait on itself.
    [ "${_NIX_QUEUE_LOCK_HELD:-0}" = "1" ] && return 1
    command -v sg >/dev/null 2>&1 || return 1
    script=$0
    case "$script" in
        /*) ;;
        *) script=$(readlink -f -- "$script" 2>/dev/null) || return 1 ;;
    esac
    [ -f "$script" ] || return 1
    bash_bin=${BASH:-bash}
    # Avoid replacing the process when the membership did not land, as can
    # happen with directory-managed accounts. sg(1) makes the requested group
    # effective, so id -gn reports it.
    if [ "$(sg "$group" -c 'id -gn' 2>/dev/null)" != "$group" ]; then
        return 1
    fi
    export _NIX_DAEMON_SG_REEXEC=1
    export _NIX_REEXEC_BASH="$bash_bin"
    export _NIX_REEXEC_SCRIPT="$script"
    printf 'Continuing this run with the "%s" group; log out and back in to use Nix from other applications.\n' "$group"
    exec sg "$group" -c 'exec "$_NIX_REEXEC_BASH" "$_NIX_REEXEC_SCRIPT"'
}

# Ensure the invoking user can talk to the local Nix daemon. A disabled
# distro-provided daemon is started first; socket access is then repaired for
# the same Nix-specific groups the distributions use, and the current script is
# re-executed so the whole run benefits; the membership then applies to every
# future login as well. Any other group is reported instead of being modified
# silently.
_nix_ensure_daemon_access() {
    local socket group user
    [ "${_NIX_DAEMON_ACCESS_OK:-0}" = "1" ] && return 0
    [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ] && return 0
    _nix_ensure_daemon_running || return $?
    socket=$(_nix_daemon_blocked_socket) || return 0
    group=$(_nix_daemon_socket_group "$socket") || group=""
    if [ -z "$group" ]; then
        printf 'The Nix daemon socket %s is not accessible.\n' "$socket" >&2
        printf 'Check that nix-daemon is running and that this user may use the socket.\n' >&2
        return 1
    fi
    case "$group" in
        nix-users|nixbld) ;;
        *)
            printf 'The Nix daemon socket %s belongs to the "%s" group, which LinuxToys does not manage automatically.\n' "$socket" "$group" >&2
            printf 'Add %s to that group, log out and back in, then retry.\n' "${USER:-$(id -un)}" >&2
            return 1
            ;;
    esac
    user="${USER:-$(id -un)}"
    if ! _nix_user_in_group "$group"; then
        printf 'Nix daemon access is restricted to the "%s" group.\n' "$group"
        printf 'Adding %s to "%s" so Nix packages can be managed...\n' "$user" "$group"
        declare -F sudo_ >/dev/null 2>&1 || {
            printf 'Administrator access is required to add %s to the "%s" group.\n' "$user" "$group" >&2
            return 1
        }
        sudo_ usermod -aG "$group" "$user" || {
            printf 'Could not add %s to the "%s" group.\n' "$user" "$group" >&2
            return 1
        }
    fi
    if _nix_reexec_with_group "$group"; then
        _NIX_DAEMON_ACCESS_OK=1
        return 0
    fi
    printf 'The Nix daemon socket is restricted to the "%s" group.\n' "$group" >&2
    printf 'Log out and back in so the new group membership takes effect, then run the Nix setup again.\n' >&2
    return 1
}

# ---------------------------------------------------------------------------
# Generations
# ---------------------------------------------------------------------------

_nix_generation_profile() {
    case "$1" in
        system) printf '%s\n' /nix/var/nix/profiles/system ;;
        home-manager) printf '%s\n' "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/home-manager" ;;
        *) return 1 ;;
    esac
}

_nix_generation_link() {
    local scope="$1" generation="$2" profile
    [[ "$generation" =~ ^[1-9][0-9]*$ ]] || return 1
    profile=$(_nix_generation_profile "$scope") || return 1
    printf '%s\n' "${profile}-${generation}-link"
}

_nix_generation_is_current() {
    local profile="$1" link="$2" profile_target link_target
    profile_target=$(readlink -f -- "$profile" 2>/dev/null) || return 1
    link_target=$(readlink -f -- "$link" 2>/dev/null) || return 1
    [ -n "$profile_target" ] && [ "$profile_target" = "$link_target" ]
}

nix_generation_switch() {
    local scope="$1" generation="$2" profile link nix_env
    [[ "$scope" == "home-manager" || "$scope" == "system" ]] || {
        printf 'Invalid Nix generation scope: %s\n' "$scope" >&2
        return 1
    }
    [[ "$generation" =~ ^[1-9][0-9]*$ ]] || {
        printf 'Invalid Nix generation: %s\n' "$generation" >&2
        return 1
    }
    _nix_ensure_daemon_access || return $?
    profile=$(_nix_generation_profile "$scope") || return 1
    link=$(_nix_generation_link "$scope" "$generation") || return 1
    [ -e "$link" ] || {
        printf 'Nix generation %s no longer exists.\n' "$generation" >&2
        return 1
    }
    if [ "$scope" = "system" ]; then
        nix_env=$(_nix_system_env_bin) || {
            printf 'nix-env is not available.\n' >&2
            return 1
        }
        sudo_ "$nix_env" --profile "$profile" --switch-generation "$generation" \
            || return $?
        sudo_ "$profile/bin/switch-to-configuration" switch
    else
        nix_env=$(_nix_env_bin) || {
            printf 'nix-env is not available.\n' >&2
            return 1
        }
        "$nix_env" --profile "$profile" --switch-generation "$generation" \
            || return $?
        "$profile/activate"
    fi
}

nix_generation_delete() {
    local scope="$1" generation="$2" profile link nix_env
    [[ "$scope" == "home-manager" || "$scope" == "system" ]] || {
        printf 'Invalid Nix generation scope: %s\n' "$scope" >&2
        return 1
    }
    [[ "$generation" =~ ^[1-9][0-9]*$ ]] || {
        printf 'Invalid Nix generation: %s\n' "$generation" >&2
        return 1
    }
    _nix_ensure_daemon_access || return $?
    profile=$(_nix_generation_profile "$scope") || return 1
    link=$(_nix_generation_link "$scope" "$generation") || return 1
    [ -e "$link" ] || {
        printf 'Nix generation %s no longer exists.\n' "$generation" >&2
        return 1
    }
    if _nix_generation_is_current "$profile" "$link"; then
        printf 'The current Nix generation cannot be deleted.\n' >&2
        return 1
    fi
    if [ "$scope" = "system" ]; then
        nix_env=$(_nix_system_env_bin) || {
            printf 'nix-env is not available.\n' >&2
            return 1
        }
        sudo_ "$nix_env" --profile "$profile" --delete-generations "$generation"
    else
        nix_env=$(_nix_env_bin) || {
            printf 'nix-env is not available.\n' >&2
            return 1
        }
        "$nix_env" --profile "$profile" --delete-generations "$generation"
    fi
}

# ---------------------------------------------------------------------------
# Non-NixOS NVIDIA driver integration
# ---------------------------------------------------------------------------

# Home Manager's genericLinux GPU target ships Mesa by default. Proprietary
# NVIDIA users need the nvidia block, and its version/hash must match the host
# driver exactly:
#   https://home-manager.dev/manual/unstable/usage/gpu-non-nixos.html
# LinuxToys detects the host driver, pins its .run archive hash once per
# version, and renders that block into a separate generated module. Nix
# applications then find it through /run/opengl-driver, exactly like on NixOS,
# without touching the host's global library search path.

_nix_nvidia_arch() {
    case "$(uname -m)" in
        x86_64|amd64) printf '%s\n' "x86_64" ;;
        aarch64|arm64) printf '%s\n' "aarch64" ;;
        *) return 1 ;;
    esac
}

_nix_nvidia_lib_dirs() {
    local dir
    if [ -n "${LINUXTOYS_NIX_NVIDIA_LIB_DIRS:-}" ]; then
        local IFS=:
        for dir in $LINUXTOYS_NIX_NVIDIA_LIB_DIRS; do
            [ -n "$dir" ] && [ -d "$dir" ] && printf '%s\n' "$dir"
        done
        return 0
    fi
    for dir in \
        /usr/lib/x86_64-linux-gnu /usr/lib64 /usr/lib \
        /lib64 /lib /usr/lib/aarch64-linux-gnu; do
        [ -d "$dir" ] && printf '%s\n' "$dir"
    done
}

# Whether the host has the proprietary NVIDIA userspace stack installed. The
# kernel module may be temporarily unloaded, so the libraries are the marker;
# the version probe below then decides whether it is actually in use.
_nix_nvidia_userspace_present() {
    local dir file
    while IFS= read -r dir; do
        for file in \
            "$dir"/libGLX_nvidia.so* \
            "$dir"/libEGL_nvidia.so* \
            "$dir"/libnvidia-glcore.so*; do
            [ -e "$file" ] && return 0
        done
    done < <(_nix_nvidia_lib_dirs)
    return 1
}

# Exact host driver version as Home Manager's nvidia.version option expects it.
# /proc is preferred because it comes from the loaded kernel module; nvidia-smi
# is the fallback (and also covers hosts that keep the module on-demand).
_nix_nvidia_driver_version() {
    local version="" smi
    if [ -n "${LINUXTOYS_NIX_NVIDIA_VERSION:-}" ]; then
        version="$LINUXTOYS_NIX_NVIDIA_VERSION"
    elif [ -r /proc/driver/nvidia/version ]; then
        version=$(sed -n 's/.*Kernel Module[[:space:]]\{1,\}\([0-9][0-9.]*\).*/\1/p' \
            /proc/driver/nvidia/version 2>/dev/null | head -n1) || version=""
    fi
    if [ -z "$version" ]; then
        for smi in /usr/bin/nvidia-smi /usr/sbin/nvidia-smi /usr/local/bin/nvidia-smi; do
            [ -x "$smi" ] && break
            smi=""
        done
        if [ -z "$smi" ]; then
            smi=$(command -v nvidia-smi 2>/dev/null) || smi=""
        fi
        if [ -n "$smi" ]; then
            version=$("$smi" --query-gpu=driver_version --format=csv,noheader \
                2>/dev/null | head -n1 | tr -d '[:space:]') || version=""
        fi
    fi
    [[ "$version" =~ ^[0-9]{3}\.[0-9]{2,3}(\.[0-9]{2,3})?$ ]] || return 1
    printf '%s\n' "$version"
}

# targets.genericLinux.gpu.nvidia landed in Home Manager 25.11. On older
# releases the option does not exist, so LinuxToys keeps the Mesa fallback
# instead of generating a module that would fail evaluation.
_nix_hm_supports_nvidia() {
    local bin version
    bin=$(_nix_hm_bin) || return 1
    version=$("$bin" --version 2>&1 | head -n1) || version=""
    [[ "$version" =~ ^([0-9]+)\.([0-9]+) ]] || return 1
    local major="${BASH_REMATCH[1]}" minor="${BASH_REMATCH[2]}"
    (( major > 25 || (major == 25 && minor >= 11) ))
}

# Nixpkgs fetches the same upstream archive; its mirror layout differs between
# x86_64 (Linux-x86_64) and aarch64 (aarch64, without the Linux- prefix).
_nix_nvidia_runfile_url() {
    local version="$1" arch url
    arch=$(_nix_nvidia_arch) || return 1
    case "$arch" in
        x86_64) url="https://us.download.nvidia.com/XFree86/Linux-x86_64/${version}/NVIDIA-Linux-x86_64-${version}.run" ;;
        aarch64) url="https://us.download.nvidia.com/XFree86/aarch64/${version}/NVIDIA-Linux-aarch64-${version}.run" ;;
        *) return 1 ;;
    esac
    printf '%s\n' "$url"
}

_nix_nvidia_hash_cache() {
    printf '%s/nvidia-runfile\n' "$(_nix_durable_dir)"
}

# Return the flat-file sha256 of the exact NVIDIA .run archive. The hash is
# cached per version so the large download happens once; a user-supplied
# LINUXTOYS_NIX_NVIDIA_SHA256 skips it entirely.
_nix_nvidia_runfile_hash() {
    local version="$1" arch cache cached_version="" cached_arch="" cached_hash=""
    local url content log hash key value line
    arch=$(_nix_nvidia_arch) || return 1

    if [ -n "${LINUXTOYS_NIX_NVIDIA_SHA256:-}" ]; then
        case "$LINUXTOYS_NIX_NVIDIA_SHA256" in
            sha256-*=) printf '%s\n' "$LINUXTOYS_NIX_NVIDIA_SHA256"; return 0 ;;
            *)
                printf 'Invalid LINUXTOYS_NIX_NVIDIA_SHA256: expected sha256-...=.\n' >&2
                return 1
                ;;
        esac
    fi

    cache=$(_nix_nvidia_hash_cache)
    if [ -r "$cache" ]; then
        while IFS= read -r line; do
            key=${line%%=*}
            value=${line#*=}
            case "$key" in
                version) cached_version="$value" ;;
                arch) cached_arch="$value" ;;
                hash) cached_hash="$value" ;;
            esac
        done <"$cache"
        if [ "$cached_version" = "$version" ] && [ "$cached_arch" = "$arch" ]; then
            case "$cached_hash" in
                sha256-*=) printf '%s\n' "$cached_hash"; return 0 ;;
            esac
        fi
    fi

    url=$(_nix_nvidia_runfile_url "$version") || return 1
    local nix
    nix=$(_nix_bin) || {
        printf 'Could not locate the Nix client to fetch the NVIDIA driver archive.\n' >&2
        return 1
    }
    printf 'Fetching the NVIDIA %s driver archive to compute its Nix hash (one-time download)...\n' \
        "$version" >&2
    log=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nvidia-prefetch.XXXXXX") || return 1
    if content=$("$nix" --extra-experimental-features "nix-command" \
        store prefetch-file --json --hash-type sha256 "$url" 2>"$log"); then
        hash=$(printf '%s' "$content" | python3 -c \
            'import json,sys; print(json.load(sys.stdin).get("hash", ""))' 2>/dev/null) \
            || hash=""
    else
        tail -n 5 "$log" >&2 || true
        rm -f -- "$log"
        printf 'Could not fetch %s.\n' "$url" >&2
        printf 'Set LINUXTOYS_NIX_NVIDIA_SHA256 to the hash printed by "nix store prefetch-file %s" to skip the download.\n' \
            "$url" >&2
        return 1
    fi
    rm -f -- "$log"
    case "$hash" in
        sha256-*=) ;;
        *)
            printf 'The NVIDIA driver archive hash could not be parsed.\n' >&2
            return 1
            ;;
    esac

    mkdir -p -- "$(_nix_durable_dir)" 2>/dev/null || return 1
    local temporary
    temporary=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nvidia-hash.XXXXXX") || return 1
    printf 'version=%s\narch=%s\nhash=%s\n' "$version" "$arch" "$hash" >"$temporary" \
        || { rm -f -- "$temporary"; return 1; }
    chmod 0600 "$temporary" 2>/dev/null || true
    mv -f -- "$temporary" "$cache" || { rm -f -- "$temporary"; return 1; }
    printf '%s\n' "$hash"
}

_nix_nvidia_module_path() {
    printf '%s/linuxtoys-nvidia.nix\n' \
        "$(dirname -- "$(_nix_module_for_scope home-manager)")"
}

_nix_nvidia_module_version() {
    local module version
    module=$(_nix_nvidia_module_path)
    [ -s "$module" ] || return 1
    version=$(sed -n 's/^# LinuxToys NVIDIA driver state: version=\([0-9][0-9.]*\).*/\1/p' \
        "$module" 2>/dev/null | head -n1) || version=""
    [[ "$version" =~ ^[0-9]{3}\.[0-9]{2,3}(\.[0-9]{2,3})?$ ]] || return 1
    printf '%s\n' "$version"
}

# A user-managed nvidia block wins over the generated defaults; detect it so
# LinuxToys does not fight the user's own version/hash and considers the setup
# ready even when its generated module stays empty.
_nix_user_nvidia_configured() {
    local path block
    for path in \
        "$(_nix_hm_module)" \
        "$(_nix_hm_config_file)" \
        "$(_nix_hm_dir)/home.nix" \
        "$(_nix_hm_dir)/default.nix" \
        "$(_nix_hm_dir)/flake.nix"; do
        [ -f "$path" ] || continue
        [ "$path" = "$(_nix_nvidia_module_path)" ] && continue
        grep -v '^[[:space:]]*#' "$path" 2>/dev/null \
            | grep -qsE '(targets\.genericLinux\.)?gpu\.nvidia\.enable[[:space:]]*=[[:space:]]*(lib\.)?(mkDefault[[:space:]]+|mkForce[[:space:]]+)?true' \
            && return 0
        block=$(sed -n '/nvidia[[:space:]]*=/,/}/p' "$path" 2>/dev/null \
            | grep -v '^[[:space:]]*#' || true)
        if [ -n "$block" ] \
            && printf '%s\n' "$block" \
                | grep -qsE 'enable[[:space:]]*=[[:space:]]*(lib\.)?(mkDefault[[:space:]]+|mkForce[[:space:]]+)?true'; then
            return 0
        fi
    done
    return 1
}

_nix_render_empty_nvidia() {
    cat <<'EOF'
{ ... }:

# Generated by LinuxToys. NVIDIA driver integration for Nix packages.
{
}
EOF
}

_nix_render_nvidia() {
    local version="$1" hash="$2" arch
    arch=$(_nix_nvidia_arch) || arch="unknown"
    # Keep the module keys static and gate the values with a plain if. Testing
    # `options ? ...` while building the module's top-level attrset forces the
    # merged option set, which re-evaluates this module and recurses. A plain
    # if also avoids defining the options on Home Manager releases that do
    # not have them yet (mkIf would still register their names).
    cat <<EOF
{ lib, options, ... }:

# Generated by LinuxToys. NVIDIA driver integration for Nix packages.
# LinuxToys NVIDIA driver state: version=$version arch=$arch
{
  config = if options ? targets.genericLinux.gpu.nvidia then {
    # nixpkgs.config is a plain attrset, not a structured option set: a
    # mkDefault wrapper here would remain in the value instead of resolving.
    nixpkgs.config.nvidia.acceptLicense = true;
    targets.genericLinux.gpu.nvidia = {
      enable = lib.mkDefault true;
      version = lib.mkDefault "$version";
      sha256 = lib.mkDefault "$hash";
    };
  } else { };
}
EOF
}

# Build the module content for the current host. Returns 3 when the driver
# version cannot be probed but an existing pin should be kept untouched (a
# transient nvidia-smi/module failure must not silently drop acceleration).
_nix_nvidia_desired_content() {
    local version hash

    case "${LINUXTOYS_NIX_NVIDIA:-auto}" in
        0|false|no)
            _nix_render_empty_nvidia
            return 0
            ;;
    esac

    if _nix_user_nvidia_configured; then
        _nix_render_empty_nvidia
        return 0
    fi

    if ! _nix_nvidia_userspace_present && [ "${LINUXTOYS_NIX_NVIDIA:-auto}" != "1" ]; then
        _nix_render_empty_nvidia
        return 0
    fi

    if ! _nix_hm_supports_nvidia; then
        printf 'This Home Manager release has no targets.genericLinux.gpu.nvidia support; update Home Manager for NVIDIA acceleration (using the Mesa fallback).\n' >&2
        _nix_render_empty_nvidia
        return 0
    fi

    if ! _nix_should_allow_unfree; then
        printf 'NVIDIA drivers are unfree. Enable unfree Nix packages, then retry the GPU setup.\n' >&2
        return 1
    fi

    version=$(_nix_nvidia_driver_version) || return 3
    hash=$(_nix_nvidia_runfile_hash "$version") || return 1
    _nix_render_nvidia "$version" "$hash"
}

_nix_ensure_nvidia_module() {
    local target content rc=0
    _NIX_NVIDIA_CHANGED=0
    target=$(_nix_nvidia_module_path)

    content=$(_nix_nvidia_desired_content) || rc=$?
    if [ "$rc" -eq 3 ]; then
        if [ -n "$(_nix_nvidia_module_version)" ]; then
            printf 'Could not determine the NVIDIA driver version; keeping the existing Nix driver pin.\n' >&2
            return 0
        fi
        content=$(_nix_render_empty_nvidia)
    elif [ "$rc" -ne 0 ]; then
        return 1
    fi

    if [ -f "$target" ] && [ "$(cat -- "$target")" = "$content" ]; then
        return 0
    fi
    _nix_write_file "$target" "$content" || return 1
    _NIX_NVIDIA_CHANGED=1
    return 0
}

_nix_nvidia_setup_current() {
    local configured host_version
    configured=$(_nix_nvidia_module_version) || configured=""

    if _nix_user_nvidia_configured; then
        return 0
    fi

    case "${LINUXTOYS_NIX_NVIDIA:-auto}" in
        0|false|no)
            [ -z "$configured" ]
            return
            ;;
    esac

    if ! _nix_nvidia_userspace_present && [ "${LINUXTOYS_NIX_NVIDIA:-auto}" != "1" ]; then
        [ -z "$configured" ]
        return
    fi

    if ! _nix_hm_supports_nvidia; then
        [ -z "$configured" ]
        return
    fi

    if ! host_version=$(_nix_nvidia_driver_version); then
        # The userspace stack is installed but no loaded module/driver version
        # is available (for example an Optimus laptop currently on the iGPU).
        # Treat the current state as valid so readiness does not loop; setup
        # will pin the driver once the module is usable.
        return 0
    fi
    [ -n "$configured" ] || return 1
    [ "$configured" = "$host_version" ]
}

# ---------------------------------------------------------------------------
# Multi-GPU PRIME offloading
# ---------------------------------------------------------------------------

_nix_gpu_offload_module_path() {
    printf '%s/linuxtoys-gpu-offload.nix\n' \
        "$(dirname -- "$(_nix_module_for_scope home-manager)")"
}

_nix_render_empty_gpu_offload() {
    cat <<'EOF'
{ ... }:

# Generated by LinuxToys. PRIME GPU offloading for Nix packages.
{
}
EOF
}

_nix_render_gpu_offload() {
    local install_script="$1" card="$2"
    # Same static-keys rule as the NVIDIA module: never test `options ? ...`
    # while constructing the module result, and use a plain if so an older Home
    # Manager without the nixGL PRIME option does not see these definitions.
    cat <<EOF
{ lib, options, ... }:

# Generated by LinuxToys. PRIME GPU offloading for Nix packages.
# LinuxToys GPU offload state: install=${install_script} card=${card}
{
  config = if options ? targets.genericLinux.nixGL.prime.installScript then {
    targets.genericLinux.nixGL.prime = {
      installScript = lib.mkDefault "${install_script}";
      card = lib.mkDefault "${card}";
    };
  } else { };
}
EOF
}

# Ask the Python helper for the PRIME profile of the current hardware. This is
# the same scan the login service uses, so a newly attached/hotplugged GPU is
# detected without duplicating sysfs parsing in Bash.
_nix_gpu_offload_profile() {
    local output line key value
    _NIX_OFFLOAD_REQUIRED=0
    _NIX_OFFLOAD_INSTALL=""
    _NIX_OFFLOAD_CARD=""
    output=$(_nix_gpu_service_cli offload-profile 2>/dev/null) || return 1
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        key=${line%%=*}
        value=${line#*=}
        case "$key" in
            offload_required) _NIX_OFFLOAD_REQUIRED="$value" ;;
            offload_install) _NIX_OFFLOAD_INSTALL="$value" ;;
            offload_card) _NIX_OFFLOAD_CARD="$value" ;;
        esac
    done <<<"$output"
    [ "$_NIX_OFFLOAD_REQUIRED" = "1" ] \
        && [ -n "$_NIX_OFFLOAD_INSTALL" ] \
        && [ -n "$_NIX_OFFLOAD_CARD" ]
}

_nix_gpu_offload_state() {
    local module install_script="" card=""
    module=$(_nix_gpu_offload_module_path)
    [ -s "$module" ] || return 1
    read -r install_script card < <(
        sed -n 's/^# LinuxToys GPU offload state: install=\([a-z]*\) card=\([^ ]*\).*/\1 \2/p' \
            "$module" 2>/dev/null | head -n1
    )
    [ -n "$install_script" ] && [ -n "$card" ] || return 1
    printf '%s\n%s\n' "$install_script" "$card"
}

_nix_user_gpu_offload_configured() {
    local path block
    for path in \
        "$(_nix_hm_module)" \
        "$(_nix_hm_config_file)" \
        "$(_nix_hm_dir)/home.nix" \
        "$(_nix_hm_dir)/default.nix" \
        "$(_nix_hm_dir)/flake.nix"; do
        [ -f "$path" ] || continue
        [ "$path" = "$(_nix_gpu_offload_module_path)" ] && continue
        grep -v '^[[:space:]]*#' "$path" 2>/dev/null \
            | grep -qsE 'nixGL\.prime\.installScript[[:space:]]*=' \
            && return 0
        block=$(sed -n '/nixGL\.prime[[:space:]]*=/,/^[[:space:]]*};/p' "$path" 2>/dev/null \
            | grep -v '^[[:space:]]*#' || true)
        if [ -n "$block" ] && printf '%s\n' "$block" | grep -qs 'installScript'; then
            return 0
        fi
        block=$(sed -n '/nixGL[[:space:]]*=/,/^[[:space:]]*};/p' "$path" 2>/dev/null \
            | grep -v '^[[:space:]]*#' || true)
        if [ -n "$block" ] \
            && printf '%s\n' "$block" | grep -qs 'prime' \
            && printf '%s\n' "$block" | grep -qs 'installScript'; then
            return 0
        fi
    done
    return 1
}

_nix_ensure_gpu_offload_module() {
    local target content rc=0
    _NIX_GPU_OFFLOAD_CHANGED=0
    target=$(_nix_gpu_offload_module_path)

    if _nix_user_gpu_offload_configured; then
        content=$(_nix_render_empty_gpu_offload)
    elif _nix_gpu_offload_profile; then
        content=$(_nix_render_gpu_offload \
            "$_NIX_OFFLOAD_INSTALL" "$_NIX_OFFLOAD_CARD")
    else
        content=$(_nix_render_empty_gpu_offload)
    fi
    rc=$?

    if [ "$rc" -ne 0 ]; then
        return 1
    fi
    if [ -f "$target" ] && [ "$(cat -- "$target")" = "$content" ]; then
        return 0
    fi
    _nix_write_file "$target" "$content" || return 1
    _NIX_GPU_OFFLOAD_CHANGED=1
    return 0
}

_nix_gpu_offload_setup_current() {
    local state install_script card
    if _nix_user_gpu_offload_configured; then
        return 0
    fi
    state=$(_nix_gpu_offload_state 2>/dev/null) || state=""
    install_script=""
    card=""
    if [ -n "$state" ]; then
        install_script=${state%%$'\n'*}
        card=${state#*$'\n'}
    fi
    if _nix_gpu_offload_profile; then
        _nix_module_imports_gpu_offload || return 1
        [ "$install_script" = "$_NIX_OFFLOAD_INSTALL" ] \
            && [ "$card" = "$_NIX_OFFLOAD_CARD" ]
        return
    fi
    [ -z "$install_script" ]
}

_nix_module_imports_gpu_offload() {
    local module
    module=$(_nix_module_for_scope home-manager)
    [ -f "$module" ] || return 1
    grep -qF './linuxtoys-gpu-offload.nix' "$module"
}

# Legacy LinuxToys versions exported /run/opengl-driver paths into the host
# environment. Both files are ours, so their presence is enough to request the
# cleanup even when the variable values were merged with user entries.
_nix_gpu_env_polluted() {
    local root="${LINUXTOYS_NIX_GPU_ENV_ROOT:-}"
    [ -e "${root}/etc/environment.d/90-linuxtoys-nix-graphics.conf" ] && return 0
    [ -e "${root}/etc/profile.d/90-linuxtoys-nix-graphics.sh" ] && return 0
    [ -r "${root}/etc/environment" ] || return 1
    grep -qsE '^(LD_LIBRARY_PATH|LIBGL_DRIVERS_PATH|LIBVA_DRIVERS_PATH|VDPAU_DRIVER_PATH|VK_DRIVER_FILES|VK_ICD_FILENAMES|__EGL_VENDOR_LIBRARY_FILENAMES|__EGL_EXTERNAL_PLATFORM_CONFIG_DIRS|OCL_ICD_VENDORS)=.*/run/opengl-driver' \
        "${root}/etc/environment"
}

_nix_cleanup_gpu_env() {
    _nix_gpu_env_polluted || return 0
    local script helper rc=0
    script=$(_nix_gpu32_script)
    [ -r "$script" ] || return 1
    declare -F sudo_ >/dev/null 2>&1 || return 1
    helper=$(mktemp /tmp/linuxtoys-nix-gpu-env.XXXXXX 2>/dev/null) \
        || helper=$(mktemp /var/tmp/linuxtoys-nix-gpu-env.XXXXXX 2>/dev/null) \
        || return 1
    if ! cp -- "$script" "$helper" || ! chmod 0755 "$helper"; then
        rm -f -- "$helper"
        return 1
    fi
    local -a environment=()
    if [ -n "${LINUXTOYS_NIX_GPU_ENV_ROOT:-}" ]; then
        environment+=(
            "LINUXTOYS_NIX_GPU32_ENVIRONMENT=${LINUXTOYS_NIX_GPU_ENV_ROOT}/etc/environment"
            "LINUXTOYS_NIX_GPU32_ENV_DIR=${LINUXTOYS_NIX_GPU_ENV_ROOT}/etc/environment.d"
            "LINUXTOYS_NIX_GPU32_PROFILE=${LINUXTOYS_NIX_GPU_ENV_ROOT}/etc/profile.d/90-linuxtoys-nix-graphics.sh"
        )
    fi
    if [ "${LINUXTOYS_NIX_GPU32_ALLOW_UNPRIVILEGED:-0}" = "1" ]; then
        environment+=("LINUXTOYS_NIX_GPU32_ALLOW_UNPRIVILEGED=1")
    fi
    if [ "${#environment[@]}" -gt 0 ]; then
        sudo_ env "${environment[@]}" bash "$helper" cleanup-env || rc=$?
    else
        sudo_ bash "$helper" cleanup-env || rc=$?
    fi
    # If the 32-bit boot service is installed, its script must be replaced too;
    # otherwise the old copy's refresh would export the paths again on reboot.
    # Current releases install it under /var/lib; keep updating the legacy
    # /usr/local copy when an older installation still has one.
    if [ -z "${LINUXTOYS_NIX_GPU_ENV_ROOT:-}" ]; then
        local installed
        for installed in \
            /var/lib/linuxtoys/nix-gpu32 \
            /usr/local/lib/linuxtoys/nix-gpu32; do
            [ -e "$installed" ] || continue
            if ! sudo_ install -D -m 0755 -- "$helper" "$installed"; then
                # An immutable legacy copy cannot be rewritten; the setup pass
                # installs the current helper under /var/lib and repoints the
                # boot service there. Only the writable copy is mandatory.
                if [ "$installed" != "/usr/local/lib/linuxtoys/nix-gpu32" ]; then
                    rc=1
                fi
            fi
        done
    fi
    rm -f -- "$helper"
    return "$rc"
}

# Nix packages on a non-NixOS host load the host GPU stack through Home
# Manager's genericLinux GPU target. NixOS already provides /run/opengl-driver,
# and gregOS bind-mounts its own driver bundle there.
nix_gpu_supported() {
    nix_is_nixos && return 1
    if declare -F is_gregos >/dev/null 2>&1 && is_gregos; then
        return 1
    fi
    return 0
}

nix_gpu_configured() {
    local path
    for path in \
        "$(_nix_hm_module)" \
        "$(_nix_hm_config_file)" \
        "$(_nix_hm_dir)/home.nix" \
        "$(_nix_hm_dir)/default.nix" \
        "$(_nix_hm_dir)/flake.nix"; do
        [ -f "$path" ] || continue
        grep -qsE '(^|[[:space:]{;])(targets\.genericLinux\.)?gpu\.enable[[:space:]]*=[[:space:]]*(lib\.)?(mkDefault[[:space:]]+|mkForce[[:space:]]+)?true' "$path" \
            && return 0
    done
    return 1
}

# Home Manager's genericLinux target is what publishes the user profile's XDG
# data directories (application menu entries, icons, MIME types) to the desktop
# session via systemd user environment. On non-NixOS hosts LinuxToys enables it
# so Nix-installed GUI applications get a launcher on KDE/GNOME and every other
# desktop that reads XDG_DATA_DIRS. An explicit true or false from the user is
# authoritative and stops the migration from rewriting the module again.
_nix_generic_linux_configured() {
    local path
    for path in \
        "$(_nix_hm_module)" \
        "$(_nix_hm_config_file)" \
        "$(_nix_hm_dir)/home.nix" \
        "$(_nix_hm_dir)/default.nix" \
        "$(_nix_hm_dir)/flake.nix"; do
        [ -f "$path" ] || continue
        grep -qsE '^[[:space:]]*(targets\.)?genericLinux\.enable[[:space:]]*=[[:space:]]*(lib\.)?(mkDefault[[:space:]]+|mkForce[[:space:]]+)?(true|false)([[:space:]]*;)?[[:space:]]*(#.*)?$' "$path" \
            && return 0
        # Nested form: genericLinux = { enable = true|false; ... };
        awk '
            function braces(line,   n, i) {
                n = 0
                for (i = 1; i <= length(line); i++) {
                    if (substr(line, i, 1) == "{") n++
                    else if (substr(line, i, 1) == "}") n--
                }
                return n
            }
            function enable_value(line) {
                return line ~ /^[[:space:]]*enable[[:space:]]*=[[:space:]]*(lib\.)?(mkDefault[[:space:]]+|mkForce[[:space:]]+)?(true|false)([[:space:]]*;)?[[:space:]]*(#.*)?$/
            }
            function inline_enable(line) {
                return line ~ /[{][[:space:]]*enable[[:space:]]*=[[:space:]]*(lib\.)?(mkDefault[[:space:]]+|mkForce[[:space:]]+)?(true|false)/
            }
            /(^|[[:space:]])(targets\.)?genericLinux[[:space:]]*=[[:space:]]*\{/ {
                if (inline_enable($0)) { found = 1; exit }
                depth = braces($0)
                if (depth > 0) inblock = 1
                next
            }
            inblock {
                if (depth == 1 && enable_value($0)) { found = 1; exit }
                depth += braces($0)
                if (depth <= 0) inblock = 0
            }
            END { exit(found ? 0 : 1) }
        ' "$path" && return 0
    done
    return 1
}

_nix_module_imports_nvidia() {
    local module
    module=$(_nix_module_for_scope home-manager)
    [ -f "$module" ] || return 1
    grep -qF './linuxtoys-nvidia.nix' "$module"
}

# Releases before this fix joined the generated values with
# `} // lib.optionalAttrs (options ? ...)`. That forces the module system's
# option set while the module result is collected and makes Home Manager abort
# with infinite recursion. Detect it so readiness reports stale and rebuilds
# migrate the file even when the pinned driver version is unchanged.
_nix_gpu_module_legacy() {
    local module="$1"
    [ -f "$module" ] || return 1
    grep -qF 'lib.optionalAttrs (options ?' "$module" 2>/dev/null
}

# Rewrite a legacy generated module from the state it already records, without
# probing the host or downloading the driver archive again. Called before every
# Home Manager rebuild so a package install cannot fail on the old shape.
_nix_migrate_gpu_modules() {
    local module version hash state install card
    module=$(_nix_nvidia_module_path)
    if _nix_gpu_module_legacy "$module"; then
        version=$(_nix_nvidia_module_version) || version=""
        hash=$(sed -n 's/.*sha256 = lib\.mkDefault "\(sha256-[^"]*\)".*/\1/p' \
            "$module" 2>/dev/null | head -n1) || hash=""
        if [ -n "$version" ] && [ -n "$hash" ]; then
            _nix_write_file "$module" "$(_nix_render_nvidia "$version" "$hash")" \
                || return 1
        fi
    fi
    module=$(_nix_gpu_offload_module_path)
    if _nix_gpu_module_legacy "$module"; then
        state=$(_nix_gpu_offload_state 2>/dev/null) || state=""
        if [ -n "$state" ]; then
            install=${state%%$'\n'*}
            card=${state#*$'\n'}
            _nix_write_file "$module" \
                "$(_nix_render_gpu_offload "$install" "$card")" || return 1
        fi
    fi
    return 0
}

_nix_gpu_module_obsolete() {
    local module
    module=$(_nix_hm_module)
    [ -f "$module" ] || return 1
    grep -qsE '(^|[[:space:]{;])(targets\.genericLinux\.)?gpu\.enable[[:space:]]*=[[:space:]]*(lib\.)?(mkDefault[[:space:]]+|mkForce[[:space:]]+)?true' "$module" \
        && return 0
    grep -qF './linuxtoys-nvidia.nix' "$module" \
        && return 0
    grep -qF './linuxtoys-gpu-offload.nix' "$module"
}

_nix_gpu_refresh_unit_files() {
    local unit_dir="$1"
    printf '%s\n' \
        "$unit_dir/linuxtoys-nix-gpu-refresh.service" \
        "$unit_dir/graphical-session.target.wants/linuxtoys-nix-gpu-refresh.service" \
        "$unit_dir/default.target.wants/linuxtoys-nix-gpu-refresh.service"
}

_nix_gpu_setup_obsolete() {
    nix_gpu_supported && return 1
    _nix_gpu_module_obsolete && return 0
    local p unit_dir target
    for p in \
        /etc/tmpfiles.d/non-nixos-gpu.conf \
        /etc/systemd/system/non-nixos-gpu.service \
        /etc/systemd/system/multi-user.target.wants/non-nixos-gpu.service \
        /etc/systemd/system/default.target.wants/non-nixos-gpu.service \
        /nix/var/nix/gcroots/non-nixos-gpu.conf \
        /nix/var/nix/gcroots/non-nixos-gpu.service \
        /etc/systemd/system/linuxtoys-nix-graphics.service \
        /var/lib/linuxtoys/nix-graphics-32 \
        /var/lib/linuxtoys/nix-gpu32 \
        /usr/local/lib/linuxtoys/nix-gpu32 \
        /etc/environment.d/90-linuxtoys-nix-graphics.conf \
        /etc/profile.d/90-linuxtoys-nix-graphics.sh; do
        [ -e "$p" ] || [ -L "$p" ] || continue
        return 0
    done
    _nix_gpu_env_polluted && return 0
    if [ -L /run/opengl-driver ]; then
        target=$(readlink -f -- /run/opengl-driver 2>/dev/null) || target=""
        case "$target" in
            *-non-nixos-gpu|*-non-nixos-gpu/*) return 0 ;;
        esac
    fi
    unit_dir="${LINUXTOYS_NIX_GPU_UNIT_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user}"
    while IFS= read -r p; do
        [ -n "$p" ] || continue
        [ -e "$p" ] || [ -L "$p" ] || continue
        return 0
    done < <(_nix_gpu_refresh_unit_files "$unit_dir")
    return 1
}

_nix_cleanup_obsolete_gpu_setup() {
    nix_gpu_supported && return 0
    declare -F sudo_ >/dev/null 2>&1 || return 1
    local rc=0 daemon_reload=0 runtime_changed=0 stale_unit=0 gpu32_artifact=0
    local p unit_dir script target
    if _nix_gpu_env_polluted; then
        _nix_cleanup_gpu_env || rc=1
    fi
    unit_dir="${LINUXTOYS_NIX_GPU_UNIT_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user}"
    while IFS= read -r p; do
        [ -n "$p" ] || continue
        if [ -e "$p" ] || [ -L "$p" ]; then
            stale_unit=1
            break
        fi
    done < <(_nix_gpu_refresh_unit_files "$unit_dir")
    if [ "$stale_unit" -eq 1 ]; then
        if declare -F _nix_gpu_service_cli >/dev/null 2>&1; then
            _nix_gpu_service_cli uninstall >/dev/null 2>&1 || true
        fi
        # Fallback for headless runs or a failed CLI invocation: these files
        # belong to the invoking user, so remove any leftovers directly.
        while IFS= read -r p; do
            [ -n "$p" ] || continue
            if [ -e "$p" ] || [ -L "$p" ]; then
                rm -f -- "$p" || rc=1
            fi
        done < <(_nix_gpu_refresh_unit_files "$unit_dir")
    fi
    if [ -e /etc/systemd/system/non-nixos-gpu.service ] \
        || [ -L /etc/systemd/system/non-nixos-gpu.service ]; then
        if command -v systemctl >/dev/null 2>&1; then
            sudo_ systemctl disable --now non-nixos-gpu.service >/dev/null 2>&1 || true
        fi
    fi
    for p in \
        /etc/tmpfiles.d/non-nixos-gpu.conf \
        /etc/systemd/system/non-nixos-gpu.service \
        /etc/systemd/system/multi-user.target.wants/non-nixos-gpu.service \
        /etc/systemd/system/default.target.wants/non-nixos-gpu.service; do
        if [ -e "$p" ] || [ -L "$p" ]; then
            sudo_ rm -f -- "$p" || rc=1
            case "$p" in
                /etc/tmpfiles.d/*) ;;
                *) daemon_reload=1 ;;
            esac
        fi
    done
    for p in \
        /nix/var/nix/gcroots/non-nixos-gpu.conf \
        /nix/var/nix/gcroots/non-nixos-gpu.service; do
        if [ -e "$p" ] || [ -L "$p" ]; then
            sudo_ rm -f -- "$p" || rc=1
        fi
    done
    for p in \
        /etc/systemd/system/linuxtoys-nix-graphics.service \
        /var/lib/linuxtoys/nix-graphics-32 \
        /var/lib/linuxtoys/nix-gpu32 \
        /usr/local/lib/linuxtoys/nix-gpu32 \
        /etc/environment.d/90-linuxtoys-nix-graphics.conf \
        /etc/profile.d/90-linuxtoys-nix-graphics.sh; do
        if [ -e "$p" ] || [ -L "$p" ]; then
            gpu32_artifact=1
            break
        fi
    done
    script=$(_nix_gpu32_script)
    if [ "$gpu32_artifact" -eq 1 ] && [ -r "$script" ]; then
        sudo_ bash "$script" remove >/dev/null 2>&1 || rc=1
        runtime_changed=1
    fi
    if [ -L /run/opengl-driver ]; then
        target=$(readlink -f -- /run/opengl-driver 2>/dev/null) || target=""
        case "$target" in
            *-non-nixos-gpu|*-non-nixos-gpu/*)
                sudo_ rm -f -- /run/opengl-driver || rc=1
                runtime_changed=1
                ;;
        esac
    fi
    if [ "$runtime_changed" -eq 1 ] && command -v systemctl >/dev/null 2>&1 \
        && systemctl cat gregos-nix-graphics.service >/dev/null 2>&1; then
        sudo_ systemctl restart gregos-nix-graphics.service >/dev/null 2>&1 || true
    fi
    if [ "$daemon_reload" -eq 1 ] && command -v systemctl >/dev/null 2>&1; then
        sudo_ systemctl daemon-reload >/dev/null 2>&1 || true
    fi
    return "$rc"
}

_nix_repair_obsolete_gpu_setup() {
    nix_gpu_supported && return 0
    local rc=0
    if _nix_hm_paths_resolved 2>/dev/null && _nix_gpu_module_obsolete; then
        _nix_rewrite_module home-manager || rc=1
    fi
    _nix_cleanup_obsolete_gpu_setup || rc=1
    return "$rc"
}

nix_gpu64_setup_ready() {
    nix_gpu_configured || return 1
    # The base genericLinux target publishes the profile's menu entries and
    # icons; treat a module without it as stale so the login refresh and the
    # setup path upgrade it too.
    _nix_generic_linux_configured || return 1
    ! _nix_gpu_env_polluted || return 1
    [ -e /run/opengl-driver ] || return 1
    [ -e /etc/tmpfiles.d/non-nixos-gpu.conf ] \
        || [ -e /etc/systemd/system/non-nixos-gpu.service ] || return 1
    _nix_gpu_module_legacy "$(_nix_nvidia_module_path)" && return 1
    _nix_gpu_module_legacy "$(_nix_gpu_offload_module_path)" && return 1
    _nix_nvidia_setup_current || return 1
    _nix_gpu_offload_setup_current
}

# Nix's libgbm loads its backend from <runtime>/lib/gbm. Print any runtime tree
# that exists but lacks dri_gbm.so, so the app can warn instead of leaving the
# failure buried in a browser's MESA-LOADER output.
nix_gpu_missing_gbm_backends() {
    local root="${1:-/run}" runtime
    for runtime in opengl-driver opengl-driver-32; do
        [ -e "${root}/${runtime}" ] || continue
        [ -e "${root}/${runtime}/lib/gbm/dri_gbm.so" ] || printf '%s\n' "${root}/${runtime}"
    done
}

_nix_warn_missing_gbm_backends() {
    local root="${1:-/run}" runtime
    local -a missing=()
    while IFS= read -r runtime; do
        [ -n "${runtime}" ] && missing+=("${runtime}")
    done < <(nix_gpu_missing_gbm_backends "$root")
    ((${#missing[@]})) || return 0
    printf 'Warning: the Nix graphics tree has no GBM backend at %s/lib/gbm. Nix GUI applications may fall back to software rendering; update the image or Nix GPU setup.\n' \
        "${missing[*]}" >&2
}

_nix_gpu32_script() {
    local base="${SCRIPT_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)}"
    printf '%s\n' "${base}/libs/nix-gpu32.bash"
}

# 32-bit Nix GPU support is an x86_64-only complement to the Home Manager
# 64-bit target. NixOS and gregOS already provide the complete layout.
nix_gpu32_supported() {
    nix_gpu_supported || return 1
    [ "$(uname -m)" = "x86_64" ] || return 1
    local script
    script=$(_nix_gpu32_script)
    [ -r "$script" ] || return 1
    bash "$script" supported >/dev/null 2>&1
}

nix_gpu32_ready() {
    nix_gpu32_supported || return 0
    local script
    script=$(_nix_gpu32_script)
    [ -r "$script" ] || return 1
    bash "$script" status >/dev/null 2>&1
}

nix_gpu_setup_ready() {
    nix_gpu64_setup_ready || return 1
    nix_gpu32_ready
}

# Nix packages' bubblewrap wrappers bind /etc/zoneinfo. Distributions that keep
# tzdata only under /usr/share/zoneinfo leave that source path missing, so
# non-NixOS hosts get the compatibility link. NixOS provides it itself, and
# gregOS ships it in the image.
nix_zoneinfo_required() {
    nix_is_nixos && return 1
    if declare -F is_gregos >/dev/null 2>&1 && is_gregos; then
        return 1
    fi
    [ -d /usr/share/zoneinfo ]
}

nix_zoneinfo_ready() {
    nix_zoneinfo_required || return 0
    [ -e /etc/zoneinfo ] || [ -L /etc/zoneinfo ]
}

_nix_ensure_zoneinfo() {
    nix_zoneinfo_ready && return 0
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ]; then
        printf 'Skipping /etc/zoneinfo compatibility link (dry run).\n'
        return 0
    fi
    if ! sudo_ ln -s -- /usr/share/zoneinfo /etc/zoneinfo; then
        # A concurrent setup may have created the link after the readiness
        # check; accept that instead of failing the caller.
        nix_zoneinfo_ready && return 0
        return 1
    fi
    declare -F _append_transmap >/dev/null 2>&1 \
        && _append_transmap "created /etc/zoneinfo"
    return 0
}

_nix_gpu_setup_bin() {
    local candidate resolved
    for candidate in \
        "$HOME/.nix-profile/bin/non-nixos-gpu-setup" \
        "$HOME/.local/state/nix/profiles/home-manager/bin/non-nixos-gpu-setup" \
        "$HOME/.local/state/nix/profiles/profile/bin/non-nixos-gpu-setup"; do
        [ -x "$candidate" ] || continue
        resolved=$(readlink -f -- "$candidate" 2>/dev/null) || resolved="$candidate"
        printf '%s\n' "$resolved"
        return 0
    done
    candidate=$(command -v non-nixos-gpu-setup 2>/dev/null) || candidate=""
    [ -n "$candidate" ] && [ -x "$candidate" ] || return 1
    resolved=$(readlink -f -- "$candidate" 2>/dev/null) || resolved="$candidate"
    printf '%s\n' "$resolved"
}

_nix_gpu_setup_from_output() {
    local log="$1"
    [ -f "$log" ] || return 1
    grep -oE '/nix/store/[[:alnum:]]+-non-nixos-gpu/bin/non-nixos-gpu-setup' "$log" \
        | head -n1
}

# Home Manager's non-nixos-gpu-setup links its tmpfiles fragment into
# /etc/tmpfiles.d but never creates the parent directory. Hosts that keep
# tmpfiles.d only under /usr/lib (or images with a minimal /etc) abort there
# before /run/opengl-driver is created, which makes every later readiness
# check fail. Creating the standard directory is safe and idempotent.
_nix_ensure_tmpfiles_dir() {
    [ -d /etc/tmpfiles.d ] && return 0
    declare -F sudo_ >/dev/null 2>&1 || return 1
    sudo_ mkdir -p /etc/tmpfiles.d
}

# Home Manager compares the active /run/opengl-driver link with the driver
# environment it just built and prints the exact setup command when they
# differ. Keep the switch output visible while capturing that command.
_nix_run_home_manager_switch() {
    local log rc setup
    if ! nix_gpu_supported; then
        "$@"
        return $?
    fi
    log=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-hm.XXXXXX") || {
        "$@"
        return $?
    }
    "$@" 2>&1 | tee "$log"
    rc=${PIPESTATUS[0]}
    if [ "$rc" -eq 0 ]; then
        setup=$(_nix_gpu_setup_from_output "$log") || setup=""
        if [ -n "$setup" ]; then
            _NIX_GPU_SETUP_ATTEMPTED=1
            printf 'GPU drivers changed; refreshing non-NixOS GPU setup...\n'
            _nix_ensure_tmpfiles_dir || true
            sudo_ "$setup" \
                || printf 'GPU driver setup did not complete; run %s manually.\n' "$setup" >&2
        fi
    fi
    rm -f -- "$log"
    return "$rc"
}

_nix_rewrite_module() {
    local scope="$1"
    local -a current
    mapfile -t current < <(_nix_module_read_packages "$scope")
    _nix_write_module "$scope" "${current[@]}"
}

_nix_write_gpu_module() {
    _nix_rewrite_module home-manager
}

_nix_ensure_gpu64_setup() {
    nix_home_manager_available || return 0
    _nix_hm_paths_resolved || return 0
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ]; then
        printf 'Skipping 64-bit GPU setup (dry run).\n'
        return 0
    fi

    local changed=0 bin nvidia_needed=0 offload_needed=0
    _NIX_GPU_SETUP_ATTEMPTED=0
    _NIX_NVIDIA_CHANGED=0
    _NIX_GPU_OFFLOAD_CHANGED=0
    case "${LINUXTOYS_NIX_NVIDIA:-auto}" in
        0|false|no) ;;
        *)
            if _nix_nvidia_userspace_present \
                || [ "${LINUXTOYS_NIX_NVIDIA:-auto}" = "1" ]; then
                nvidia_needed=1
            fi
            ;;
    esac
    _nix_gpu_offload_profile && offload_needed=1
    if ! nix_gpu_configured; then
        _nix_write_gpu_module || return 1
        changed=1
    elif [ "$nvidia_needed" -eq 1 ] && ! _nix_module_imports_nvidia; then
        # Legacy modules predate the generated NVIDIA module; upgrade them so
        # the pinned block is actually imported.
        _nix_write_gpu_module || return 1
        changed=1
    elif [ "$offload_needed" -eq 1 ] && ! _nix_module_imports_gpu_offload; then
        # Legacy modules predate the generated PRIME offload module.
        _nix_write_gpu_module || return 1
        changed=1
    elif ! _nix_generic_linux_configured; then
        # Older generated modules only enabled the GPU sub-target, so the
        # Home Manager profile's menu entries and icons never reached the
        # desktop session. Rewriting publishes the XDG data dirs too.
        _nix_write_gpu_module || return 1
        changed=1
    fi
    # Pin (or clear) the NVIDIA driver block before the rebuild. A failed
    # prefetch leaves the previous module untouched instead of building a
    # Mesa-only driver environment on an NVIDIA host.
    _nix_ensure_nvidia_module || return 1
    _nix_ensure_gpu_offload_module || return 1
    if [ "${_NIX_NVIDIA_CHANGED:-0}" -eq 1 ] \
        || [ "${_NIX_GPU_OFFLOAD_CHANGED:-0}" -eq 1 ]; then
        # Regenerate the main module too so its imports/allowUnfree/GPU
        # settings match the generated NVIDIA and offload modules (an older
        # module may have been written before either existed).
        _nix_write_gpu_module || return 1
        changed=1
    fi

    bin=$(_nix_gpu_setup_bin) || bin=""
    if [ "$changed" -eq 1 ] || [ -z "$bin" ]; then
        _nix_rebuild home-manager || return 1
        bin=$(_nix_gpu_setup_bin) || bin=""
        if [ "$_NIX_GPU_SETUP_ATTEMPTED" -eq 1 ]; then
            nix_gpu64_setup_ready && return 0
            printf 'GPU driver setup did not complete; run the reported non-nixos-gpu-setup command again.\n' >&2
            return 1
        fi
    fi

    nix_gpu64_setup_ready && return 0
    [ -n "$bin" ] || {
        printf 'Could not locate non-nixos-gpu-setup after the Home Manager rebuild.\n' >&2
        return 1
    }
    _nix_ensure_tmpfiles_dir || true
    sudo_ "$bin"
}

_nix_pending_dependency_file() {
    printf '%s\n' "$(_nix_state_dir)/pending-dependencies"
}

# Remember the tools a pending rpm-ostree deployment will provide. The next
# setup run (or the login refresh service) clears the marker once the reboot
# has applied the deployment and the commands are available.
_nix_mark_pending_dependencies() {
    local directory file
    (($#)) || return 1
    directory=$(_nix_state_dir)
    mkdir -p -- "$directory" 2>/dev/null || return 1
    file=$(_nix_pending_dependency_file)
    printf '%s\n' "$@" >"$file"
}

_nix_clear_pending_dependencies() {
    rm -f -- "$(_nix_pending_dependency_file)"
}

# True when rpm-ostree reports a staged deployment waiting for the next boot.
_nix_ostree_pending_deployment() {
    local status
    is_ostree || return 1
    command -v rpm-ostree >/dev/null 2>&1 || return 1
    command -v python3 >/dev/null 2>&1 || return 1
    status=$(timeout 25 rpm-ostree status --json 2>/dev/null) || return 1
    printf '%s' "$status" | python3 -c '
import json
import sys

try:
    deployments = json.load(sys.stdin).get("deployments") or []
except Exception:
    sys.exit(1)
sys.exit(0 if deployments and not deployments[0].get("booted") else 1)
'
}

_nix_resume_pending_dependencies() {
    local file tool
    file=$(_nix_pending_dependency_file)
    [ -s "$file" ] || return 0
    while IFS= read -r tool; do
        [ -n "$tool" ] || continue
        if ! _nix_system_tool_available "$tool"; then
            printf 'Nix setup is waiting for a pending rpm-ostree deployment.\n' >&2
            printf 'Reboot to apply the dependency deployment; Nix setup will resume afterwards.\n' >&2
            return 100
        fi
    done <"$file"
    rm -f -- "$file"
    printf 'Nix setup dependencies are now available; resuming setup.\n'
    return 0
}

# Host package providing one of the unprivileged helpers the Nix subsystem
# calls. Distro naming differences are resolved here.
_nix_host_tool_package() {
    case "$1" in
        readelf) printf '%s\n' binutils ;;
        awk) printf '%s\n' gawk ;;
        *) printf '%s\n' "$1" ;;
    esac
}

# Ensure the named commands are available to the current (unprivileged) Nix
# workflow. The Nix package wrapper already carries jq/git/curl on NixOS; on
# other hosts an AppImage may have no host copies, so install the distro
# packages before a Nix action promises to work. Only the elevated GPU helper
# needs a system-visible copy, which _nix_ensure_gpu32_tools enforces.
_nix_ensure_host_tools() {
    local tool package
    local -a missing_tools=() missing_packages=()
    for tool in "$@"; do
        command -v "$tool" >/dev/null 2>&1 && continue
        missing_tools+=("$tool")
        package=$(_nix_host_tool_package "$tool")
        case " ${missing_packages[*]-} " in
            *" $package "*) ;;
            *) missing_packages+=("$package") ;;
        esac
    done
    ((${#missing_tools[@]})) || return 0

    _nix_resume_pending_dependencies || return $?
    if nix_is_nixos; then
        printf 'The Nix subsystem requires: %s.\n' "${missing_tools[*]}" >&2
        printf 'Add them to environment.systemPackages, then retry.\n' >&2
        return 1
    fi
    if ! declare -F pkg_install >/dev/null 2>&1; then
        printf 'The Nix subsystem requires: %s.\n' "${missing_tools[*]}" >&2
        printf 'Install them, then retry.\n' >&2
        return 1
    fi

    local rc=0
    ( pkg_install --ostreecheck "${missing_packages[@]}" ) || rc=$?
    if [ "$rc" -eq 0 ]; then
        for tool in "${missing_tools[@]}"; do
            if ! command -v "$tool" >/dev/null 2>&1; then
                printf 'The Nix subsystem requires %s, but it is still unavailable after installation.\n' "$tool" >&2
                return 1
            fi
        done
        _nix_clear_pending_dependencies
        return 0
    fi
    if [ "$rc" -eq 100 ] && is_ostree && _nix_ostree_pending_deployment; then
        _nix_mark_pending_dependencies "${missing_tools[@]}" || true
        return 100
    fi
    _nix_clear_pending_dependencies
    printf 'The Nix subsystem dependencies could not be installed: %s.\n' "${missing_tools[*]}" >&2
    return 1
}

_nix_ensure_jq() {
    [ "$_NIX_JQ_READY" = "1" ] && return 0
    _nix_ensure_host_tools jq || return $?
    _NIX_JQ_READY=1
}

_nix_gpu32_tools_ready() {
    _nix_system_tool_available patchelf \
        && _nix_system_tool_available readelf \
        && _nix_system_tool_available jq \
        && _nix_system_tool_available awk
}

_nix_ensure_gpu32_tools() {
    local -a packages=() tools=()
    local rc=0
    _nix_resume_pending_dependencies || return $?
    if ! _nix_system_tool_available patchelf; then
        packages+=(patchelf)
        tools+=(patchelf)
    fi
    if ! _nix_system_tool_available readelf; then
        packages+=(binutils)
        tools+=(readelf)
    fi
    if ! _nix_system_tool_available jq; then
        packages+=(jq)
        tools+=(jq)
    fi
    if ! _nix_system_tool_available awk; then
        packages+=(gawk)
        tools+=(awk)
    fi
    ((${#packages[@]})) || {
        _nix_clear_pending_dependencies
        _NIX_JQ_READY=1
        return 0
    }
    if declare -F pkg_install >/dev/null 2>&1; then
        # rpm-ostree applies newly installed packages only after a reboot.
        # Capture its exit 100 instead of letting it terminate the whole setup
        # run, then park the missing tools for the post-reboot resume.
        ( pkg_install --ostreecheck "${packages[@]}" ) || rc=$?
        if [ "$rc" -eq 0 ]; then
            if _nix_gpu32_tools_ready; then
                _nix_clear_pending_dependencies
                _NIX_JQ_READY=1
                return 0
            fi
            if is_ostree; then
                _nix_mark_pending_dependencies "${tools[@]}" || true
                return 100
            fi
            return 1
        fi
        if [ "$rc" -eq 100 ]; then
            if _nix_gpu32_tools_ready; then
                _nix_clear_pending_dependencies
                _NIX_JQ_READY=1
                return 0
            fi
            if is_ostree && _nix_ostree_pending_deployment; then
                _nix_mark_pending_dependencies "${tools[@]}" || true
            else
                # Cancellation or a failed transaction never parked a
                # deployment, so do not leave a false reboot marker behind.
                _nix_clear_pending_dependencies
            fi
        fi
        return "$rc"
    fi
    printf 'Missing 32-bit GPU bundle tools: %s\n' "${tools[*]}" >&2
    printf 'Install patchelf, binutils and jq, then retry.\n' >&2
    return 1
}

_nix_ensure_gpu32_setup() {
    local mode="${1:-setup}" script helper rc=0
    nix_gpu32_supported || return 0
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ]; then
        printf 'Skipping 32-bit GPU setup (dry run).\n'
        return 0
    fi
    script=$(_nix_gpu32_script)
    [ -r "$script" ] || return 1
    _nix_ensure_gpu32_tools || return $?
    # The helper runs elevated, but the installed tree may live below a
    # user-private directory (for example an external disk under /run/media
    # with mode 0700). Root cannot traverse that path, so stage a readable copy
    # in the system temporary directory before invoking sudo; the helper then
    # installs this copy into its root-owned system location.
    helper=$(mktemp /tmp/linuxtoys-nix-gpu32.XXXXXX 2>/dev/null) \
        || helper=$(mktemp /var/tmp/linuxtoys-nix-gpu32.XXXXXX 2>/dev/null) \
        || helper=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-gpu32.XXXXXX") \
        || return 1
    if ! cp -- "$script" "$helper" || ! chmod 0755 "$helper"; then
        rm -f -- "$helper"
        return 1
    fi
    sudo_ bash "$helper" "$mode" || rc=$?
    rm -f -- "$helper"
    [ "$rc" -eq 0 ] || return "$rc"
    if [ "$mode" = "setup" ]; then
        declare -F _append_transmap >/dev/null 2>&1 \
            && _append_transmap "installed 32-bit Nix GPU bundle"
    fi
    return 0
}

_nix_ensure_gpu_setup() {
    if ! nix_gpu_supported; then
        if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" != "1" ] && _nix_gpu_setup_obsolete; then
            _nix_repair_obsolete_gpu_setup \
                || printf 'Warning: could not remove the obsolete non-NixOS Nix GPU integration.\n' >&2
        fi
        return 0
    fi
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ]; then
        printf 'Skipping GPU setup (dry run).\n'
        return 0
    fi

    local rc=0 status=0
    _nix_cleanup_gpu_env || {
        printf 'Could not remove the legacy global Nix graphics environment overrides.\n' >&2
        rc=1
    }
    _nix_ensure_gpu64_setup || {
        status=$?
        if [ "$status" -eq 100 ] && [ "$rc" -eq 0 ]; then
            rc=100
        elif [ "$status" -ne 0 ]; then
            rc=1
        fi
    }
    _nix_ensure_gpu32_setup setup || {
        status=$?
        if [ "$status" -eq 100 ] && [ "$rc" -eq 0 ]; then
            rc=100
        elif [ "$status" -ne 0 ]; then
            rc=1
        fi
    }
    # A pending dependency deployment still gets the login service: it is
    # what finishes the 32-bit bundle automatically after the reboot.
    if [ "$rc" -eq 0 ] || [ "$rc" -eq 100 ]; then
        _nix_install_gpu_boot_service || true
    fi
    return "$rc"
}

_nix_gpu_service_cli() {
    local script="${SCRIPT_DIR:-}/app/nix_gpu_service.py"
    [ -r "$script" ] || return 1
    python3 "$script" "$@"
}

# Install/refresh the per-user login service that refreshes the NVIDIA pin
# after a host driver update. A system service cannot switch the desktop
# user's Home Manager profile, so this is a user unit (best-effort; headless
# or non-systemd sessions simply skip it).
_nix_install_gpu_boot_service() {
    nix_available || return 0
    nix_gpu_supported || return 0
    [ "$(id -u)" -ne 0 ] || return 0
    nix_home_manager_available || return 0
    nix_gpu_configured || return 0
    command -v systemctl >/dev/null 2>&1 || return 0
    if ! _nix_gpu_service_cli install >/dev/null 2>&1; then
        printf 'Warning: could not install the Nix GPU refresh login service.\n' >&2
        return 1
    fi
    return 0
}

# Invoked by the user unit after login. It intentionally performs only the
# GPU portion of nix_subsystem_ensure: a boot/login service must not rewrite
# unrelated Nix settings (allowUnfree, Home Manager installation, zoneinfo),
# and it must not reinstall the 32-bit bundle when only the legacy environment
# needs cleaning.
nix_gpu_boot_refresh() {
    nix_available || return 0
    nix_gpu_supported || return 0
    nix_home_manager_available || return 0
    _nix_hm_paths_resolved || return 0
    nix_gpu_configured || return 0

    local rc=0 status=0
    _nix_cleanup_gpu_env || status=$?
    if [ "$status" -eq 100 ] && [ "$rc" -eq 0 ]; then
        rc=100
    elif [ "$status" -ne 0 ]; then
        rc=1
    fi
    if ! nix_gpu64_setup_ready; then
        printf 'Nix GPU setup is stale; refreshing the LinuxToys integration...\n'
        status=0
        _nix_ensure_gpu64_setup || status=$?
        if [ "$status" -eq 100 ] && [ "$rc" -eq 0 ]; then
            rc=100
        elif [ "$status" -ne 0 ]; then
            rc=1
        fi
    fi
    if nix_gpu32_supported && ! nix_gpu32_ready; then
        printf 'Refreshing the 32-bit Nix GPU bundle...\n'
        status=0
        _nix_ensure_gpu32_setup refresh || status=$?
        if [ "$status" -eq 100 ] && [ "$rc" -eq 0 ]; then
            rc=100
        elif [ "$status" -ne 0 ]; then
            rc=1
        fi
    fi
    _nix_install_gpu_boot_service || true
    return "$rc"
}

nix_unfree_enabled() {
    case "${NIXPKGS_ALLOW_UNFREE:-0}" in
        1|true|yes) return 0 ;;
    esac
    local marker
    marker="$(_nix_state_dir)/allow-unfree"
    [ "$(cat "$marker" 2>/dev/null)" = "1" ] && return 0
    grep -qsE 'allowUnfree[[:space:]]*=[[:space:]]*true' \
        "$(_nix_hm_module)" \
        "$(_nix_system_module)" \
        "$HOME/.config/nixpkgs/config.nix" \
        "$(_nix_hm_dir)/home.nix" \
        "$(_nix_hm_dir)/default.nix" \
        "$(_nix_hm_dir)/flake.nix" \
        "$(_nix_system_dir)/configuration.nix" \
        2>/dev/null
}

# ---------------------------------------------------------------------------
# Module generation
# ---------------------------------------------------------------------------

_nix_should_allow_unfree() {
    local marker
    marker="$(_nix_state_dir)/allow-unfree"
    [ "$(cat "$marker" 2>/dev/null)" = "1" ] && return 0
    grep -qsE 'allowUnfree[[:space:]]*=[[:space:]]*true' \
        "$(_nix_hm_module)" "$(_nix_system_module)" 2>/dev/null && return 0
    nix_unfree_enabled
}

_nix_render_packages() {
    local scope="$1" attr host
    local -A extension_set=()
    local -A service_set=()
    shift
    while IFS= read -r host; do
        [ -n "$host" ] && extension_set["$host"]=1
    done < <(_nix_extension_hosts "$scope")
    while IFS= read -r host; do
        [ -n "$host" ] && service_set["$host"]=1
    done < <(_nix_service_names "$scope")
    for attr in "$@"; do
        _nix_valid_attr "$attr" || continue
        [ -n "${extension_set[$attr]:-}" ] && continue
        [ -n "${service_set[$attr]:-}" ] && continue
        printf '    pkgs.%s\n' "$attr"
    done
}

_nix_flakes_import_name() {
    if [ "$1" = "system" ]; then
        printf '%s\n' "linuxtoys-system-flakes.nix"
    else
        printf '%s\n' "linuxtoys-flakes.nix"
    fi
}

_nix_extensions_import_name() {
    if [ "$1" = "system" ]; then
        printf '%s\n' "linuxtoys-system-extensions.nix"
    else
        printf '%s\n' "linuxtoys-extensions.nix"
    fi
}

_nix_extensions_module_path() {
    printf '%s/%s\n' "$(dirname -- "$(_nix_module_for_scope "$1")")" \
        "$(_nix_extensions_import_name "$1")"
}

_nix_extensions_cli() {
    python3 "$SCRIPT_DIR/app/nix_extension_cli.py" "$@"
}

_nix_services_import_name() {
    if [ "$1" = "system" ]; then
        printf '%s\n' "linuxtoys-system-services.nix"
    else
        printf '%s\n' "linuxtoys-services.nix"
    fi
}

_nix_services_module_path() {
    printf '%s/%s\n' "$(dirname -- "$(_nix_module_for_scope "$1")")" \
        "$(_nix_services_import_name "$1")"
}

_nix_services_cli() {
    python3 "$SCRIPT_DIR/app/nix_service_cli.py" "$@"
}

# Services selected in the generated service module. Their `pkgs.<attr>` entry
# must not also land in the plain package list: enabling the service installs
# the matching package itself. Home Manager services are user-level; NixOS
# services are system-level.
_nix_service_names() {
    local scope="$1" module
    module=$(_nix_services_module_path "$scope")
    [ -s "$module" ] || return 0
    if command -v python3 >/dev/null 2>&1 \
        && [ -r "$SCRIPT_DIR/app/nix_service_cli.py" ] \
        && _nix_services_cli services "$module" 2>/dev/null; then
        return 0
    fi
    if command -v jq >/dev/null 2>&1; then
        sed -n 's/^# LinuxToys services state: //p' "$module" 2>/dev/null \
            | head -n 1 \
            | jq -r 'keys[]?' 2>/dev/null || true
    fi
}

_nix_render_empty_services() {
    local scope="$1" header
    if [ "$scope" = "system" ]; then
        header="{ lib, pkgs, ... }:"
    else
        header="{ pkgs, ... }:"
    fi
    cat <<EOF
$header

# Generated by LinuxToys. Nix services selected through LinuxToys are defined here.
# LinuxToys services state: {}
{
}
EOF
}

_nix_hardware_import_name() {
    printf '%s\n' "linuxtoys-system-hardware.nix"
}

_nix_hardware_module_path() {
    printf '%s/%s\n' "$(dirname -- "$(_nix_module_for_scope system)")" \
        "$(_nix_hardware_import_name)"
}

_nix_hardware_cli() {
    python3 "$SCRIPT_DIR/app/nix_hardware_cli.py" "$@"
}

# Hardware selections in the generated system hardware module. They are NixOS
# configuration, not plain packages, so their names are kept out of the package
# list.
_nix_hardware_names() {
    local module
    module=$(_nix_hardware_module_path)
    [ -s "$module" ] || return 0
    if command -v python3 >/dev/null 2>&1 \
        && [ -r "$SCRIPT_DIR/app/nix_hardware_cli.py" ] \
        && _nix_hardware_cli hardware "$module" 2>/dev/null; then
        return 0
    fi
    if command -v jq >/dev/null 2>&1; then
        sed -n 's/^# LinuxToys hardware state: //p' "$module" 2>/dev/null \
            | head -n 1 \
            | jq -r 'keys[]?' 2>/dev/null || true
    fi
}

_nix_render_empty_hardware() {
    cat <<'EOF'
{ lib, pkgs, ... }:

# Generated by LinuxToys. NixOS hardware selected through LinuxToys is defined here.
# LinuxToys hardware state: {}
{
}
EOF
}

# Hosts wrapped by the extensions module. Their plain `pkgs.<attr>` entry must
# not also land in home.packages/environment.systemPackages: the wrapper and the
# unwrapped package install the same binaries. The record inside the generated
# module is the source of truth; jq is only the fallback for a failed Python
# call, and an unreadable record filters nothing rather than guessing.
_nix_extension_hosts() {
    local scope="$1" module
    module=$(_nix_extensions_module_path "$scope")
    [ -s "$module" ] || return 0
    if command -v python3 >/dev/null 2>&1 \
        && [ -r "$SCRIPT_DIR/app/nix_extension_cli.py" ] \
        && _nix_extensions_cli hosts "$module" 2>/dev/null; then
        return 0
    fi
    if command -v jq >/dev/null 2>&1; then
        sed -n 's/^# LinuxToys extensions state: //p' "$module" 2>/dev/null \
            | head -n 1 \
            | jq -r 'keys[]?' 2>/dev/null || true
    fi
}

_nix_render_empty_extensions() {
    local scope="$1" packages
    if [ "$scope" = "system" ]; then
        packages="environment.systemPackages"
    else
        packages="home.packages"
    fi
    cat <<EOF
{ pkgs, ... }:

# Generated by LinuxToys. Extensions selected for Nix packages are wrapped here.
# LinuxToys extensions state: {}
{
  $packages = [ ];
}
EOF
}

_nix_flakes_module_path() {
    printf '%s/%s\n' "$(dirname -- "$(_nix_module_for_scope "$1")")" \
        "$(_nix_flakes_import_name "$1")"
}

_nix_render_module() {
    local scope="$1"
    shift
    local allow_unfree="" flakes_import="" gpu_enable="" maintenance=""
    local generic_linux="" flatpak_enable="" appimage_enable="" manage_nix_conf=1 services_import=""
    local hardware_import="" nvidia_import="" offload_import=""
    _nix_should_allow_unfree && allow_unfree="  nixpkgs.config.allowUnfree = true;"
    if [ "$scope" != "system" ] && nix_gpu_supported; then
        nvidia_import=" ./linuxtoys-nvidia.nix"
        offload_import=" ./linuxtoys-gpu-offload.nix"
    fi
    if [ "$scope" = "system" ]; then
        hardware_import=" ./$(_nix_hardware_import_name)"
    fi
    flakes_import="  imports = [ ./$(_nix_extensions_import_name "$scope") ./$(_nix_flakes_import_name "$scope") ./$(_nix_services_import_name "$scope")$hardware_import$nvidia_import$offload_import ];"    services_import="$flakes_import"
    if [ "$scope" != "system" ] && ! nix_is_nixos; then
        generic_linux=$(cat <<'EOF'
  # Publish the Home Manager profile's XDG data dirs (application menu
  # entries, icons, MIME types) to the desktop session so Nix-installed GUI
  # apps are discoverable. A user's explicit genericLinux setting still wins.
  targets.genericLinux.enable = lib.mkDefault true;
EOF
)
    fi
    if [ "$scope" != "system" ] && ! nix_is_nixos \
        && _nix_user_nix_conf_is_external; then
        manage_nix_conf=0
    fi
    if [ "$scope" = "system" ]; then
        _nix_feature_enabled flatpak && flatpak_enable="  services.flatpak.enable = true;"
        if _nix_feature_enabled appimage; then
            appimage_enable=$(cat <<'EOF'
  programs.appimage.enable = true;
  programs.appimage.binfmt = lib.mkDefault true;
EOF
)
        fi
    fi
    if [ "$scope" != "system" ] && nix_gpu_supported; then
        gpu_enable="  targets.genericLinux.gpu.enable = true;"
    elif [ "$scope" != "system" ] && ! nix_is_nixos; then
        # gregOS links its own kernel-matched driver stack. Enabling the base
        # genericLinux target (below) would otherwise flip Home Manager's GPU
        # target on through its own default, which gregOS must not run.
        gpu_enable="  targets.genericLinux.gpu.enable = lib.mkDefault false;"
    fi
    if [ "$scope" != "system" ] && ! nix_is_nixos; then
        if [ "$manage_nix_conf" -eq 1 ]; then
            maintenance=$(cat <<'EOF'
  # Home Manager only generates nix.conf when it knows which Nix package to
  # use. NixOS supplies one through the system module; standalone installs
  # must name it, or nix.settings below aborts the rebuild.
  nix.package = lib.mkDefault pkgs.nix;
  nix.settings.extra-experimental-features = [ "nix-command" "flakes" ];
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 14d";
  };
  nix.settings.auto-optimise-store = true;
  # LinuxToys replaces the stock nix-gc command so the newest three
  # generations survive even when they are older than two weeks.
  systemd.user.services.nix-gc.Service.ExecStart = lib.mkForce
    "${config.home.homeDirectory}/.local/share/linuxtoys/nix-gc.sh";
EOF
)
        else
            # Keep the user's nix.conf intact. Required settings were merged
            # into that file directly; nix.gc falls back to pkgs.nix.
            maintenance=$(cat <<'EOF'
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 14d";
  };
  # LinuxToys replaces the stock nix-gc command so the newest three
  # generations survive even when they are older than two weeks.
  systemd.user.services.nix-gc.Service.ExecStart = lib.mkForce
    "${config.home.homeDirectory}/.local/share/linuxtoys/nix-gc.sh";
EOF
)
        fi
    fi

    if [ "$scope" = "system" ]; then
        cat <<EOF
{ lib, pkgs, ... }:

# Generated by LinuxToys. Packages are managed through the Nix subsystem.
{
$allow_unfree
$services_import
$flatpak_enable
$appimage_enable
  environment.systemPackages = [
$NIX_TOYS_BEGIN
$(_nix_render_packages "$scope" "$@")
$NIX_TOYS_END
  ];
}
EOF
    else
        cat <<EOF
{ config, lib, pkgs, ... }:

# Generated by LinuxToys. Packages are managed through the Nix subsystem.
{
$allow_unfree
$gpu_enable
$generic_linux
$maintenance
$services_import
  home.packages = [
$NIX_TOYS_BEGIN
$(_nix_render_packages "$scope" "$@")
$NIX_TOYS_END
  ];
}
EOF
    fi
}

_nix_module_read_packages() {
    local scope="$1" module script output
    module=$(_nix_module_for_scope "$scope")
    [ -f "$module" ] || return 0
    # The parser recovers packages from the package list even when the managed
    # markers were lost, duplicated or left behind by an interrupted write.
    script=$(_nix_app_script nix_module_cli.py)
    if command -v python3 >/dev/null 2>&1 && [ -r "$script" ]; then
        if output=$(python3 "$script" packages "$module" 2>/dev/null); then
            [ -n "$output" ] && printf '%s\n' "$output"
            return 0
        fi
    fi
    sed -n "/$NIX_TOYS_BEGIN/,/$NIX_TOYS_END/p" "$module" \
        | grep -oE "pkgs\.[A-Za-z_][A-Za-z0-9_'-]*" \
        | sed 's/^pkgs\.//' || true
}

# Publish a validated Nix file. User files are moved in place; root-owned system
# files go through the shared sudo helper. A Git commit records the previous
# user state and the app change separately. The legacy one-shot .bak is only a
# fallback when Git history is unavailable.
_nix_publish_file() {
    local source="$1" target="$2" directory backup corrupt
    local internal="${LINUXTOYS_NIX_GIT_INTERNAL:-0}" git_ok=1
    directory=$(dirname -- "$target")
    backup="${target}.linuxtoys.bak"
    corrupt="${target}.linuxtoys-repair.bak"
    mkdir -p -- "$directory" 2>/dev/null || true

    if [ "$internal" != "1" ] && _nix_git_prepare "$target"; then
        git_ok=0
    fi

    if command -v nix-instantiate >/dev/null 2>&1; then
        nix-instantiate --parse "$source" >/dev/null 2>&1 || return 1
        # The corrupt snapshot is only needed when there is no Git history to
        # keep the damaged content; a Git prepare already committed it.
        if [ "$git_ok" -ne 0 ] && [ "$internal" != "1" ] \
            && [ -e "$target" ] \
            && ! nix-instantiate --parse "$target" >/dev/null 2>&1; then
            if [ -w "$directory" ]; then
                cp -p -- "$target" "$corrupt" 2>/dev/null || true
            else
                declare -F sudo_ >/dev/null 2>&1 \
                    && sudo_ cp -p -- "$target" "$corrupt" 2>/dev/null || true
            fi
        fi
    fi

    chmod 0644 "$source" 2>/dev/null || true
    if [ "$git_ok" -ne 0 ] && [ "$internal" != "1" ]; then
        if [ ! -e "$backup" ]; then
            if [ -e "$target" ]; then
                if [ -w "$directory" ]; then
                    cp -p -- "$target" "$backup" 2>/dev/null || true
                else
                    declare -F sudo_ >/dev/null 2>&1 && sudo_ cp -p -- "$target" "$backup" 2>/dev/null || true
                fi
            fi
        fi
    fi

    if [ -w "$directory" ]; then
        mv -f -- "$source" "$target" || return 1
    else
        declare -F sudo_ >/dev/null 2>&1 || { rm -f -- "$source"; return 1; }
        sudo_ install -m 0644 -- "$source" "$target" || { rm -f -- "$source"; return 1; }
        rm -f -- "$source"
    fi
    if [ "$git_ok" -eq 0 ] && [ "$internal" != "1" ]; then
        _nix_git_record "$target"
    fi
    return 0
}

_nix_write_file() {
    local target="$1" content="$2" temporary
    temporary=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix.XXXXXX") || return 1
    printf '%s\n' "$content" >"$temporary" || {
        rm -f -- "$temporary"
        return 1
    }
    if _nix_publish_file "$temporary" "$target"; then
        return 0
    fi
    rm -f -- "$temporary"
    return 1
}

_nix_write_script() {
    local target="$1" content="$2" directory temporary
    directory=$(dirname -- "$target")
    mkdir -p -- "$directory" 2>/dev/null || return 1
    temporary=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-script.XXXXXX") || return 1
    printf '%s\n' "$content" >"$temporary" || {
        rm -f -- "$temporary"
        return 1
    }
    chmod 0755 "$temporary" 2>/dev/null || true
    if mv -f -- "$temporary" "$target"; then
        return 0
    fi
    rm -f -- "$temporary"
    return 1
}

_nix_write_nix_gc_script() {
    local target content
    [ -n "${HOME:-}" ] || return 1
    target="$HOME/.local/share/linuxtoys/nix-gc.sh"
    content=$(cat <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

# Mirrors --delete-older-than 14d, but keeps the newest three generations.
keep_days=14
keep_generations=3

_nix_gc_tool() {
    local name="$1" candidate
    for candidate in "$HOME/.nix-profile/bin/$name" \
        "$HOME/.local/state/nix/profile/bin/$name" \
        "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/profile/bin/$name" \
        "${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles/home-manager/bin/$name" \
        "/nix/var/nix/profiles/per-user/${USER:-$(id -un)}/profile/bin/$name" \
        "/nix/var/nix/profiles/default/bin/$name"; do
        [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
    done
    command -v "$name" 2>/dev/null
}

nix_env=$(_nix_gc_tool nix-env) || exit 0
nix_gc=$(_nix_gc_tool nix-collect-garbage) || exit 0
nix_store=$(_nix_gc_tool nix-store) || true
now=$(date +%s)
cutoff=$((now - keep_days * 86400))

trim_profile() {
    local profile="$1" line generation rest day marker timestamp index total
    local -a generations=() delete=()
    [ -e "$profile" ] || return 0
    mapfile -t generations < <(
        "$nix_env" --profile "$profile" --list-generations 2>/dev/null \
            | awk '/^[[:space:]]*[0-9]+[[:space:]]/ { print $1, $2, ($0 ~ /current/ ? "current" : "old") }'
    )
    total=${#generations[@]}
    (( total > keep_generations )) || return 0
    for (( index = 0; index < total - keep_generations; index++ )); do
        line=${generations[index]}
        generation=${line%% *}
        rest=${line#* }
        day=${rest%% *}
        marker=${rest#* }
        [ "$marker" = "current" ] && continue
        timestamp=$(date -d "$day" +%s 2>/dev/null) || continue
        (( timestamp < cutoff )) && delete+=("$generation")
    done
    (( ${#delete[@]} )) || return 0
    "$nix_env" --profile "$profile" --delete-generations "${delete[@]}"
}

declare -A seen=()
for profile in \
    "$HOME/.nix-profile" \
    "$HOME/.local/state/nix/profiles/profile" \
    "$HOME/.local/state/nix/profiles/home-manager" \
    "$HOME/.local/state/nix/profiles/channels"; do
    resolved=$(readlink -f -- "$profile" 2>/dev/null) || resolved="$profile"
    [ -n "${seen[$resolved]:-}" ] && continue
    seen[$resolved]=1
    trim_profile "$profile" || exit 1
done

"$nix_gc" || exit 1
[ -n "$nix_store" ] && "$nix_store" --optimise || true
EOF
)
    _nix_write_script "$target" "$content"
}

# Older generated modules carry the cleanup service without nix.package, which
# makes Home Manager abort on non-NixOS; treat them as outdated so setup
# rewrites them before the next rebuild.
nix_maintenance_configured() {
    [ -f "$HOME/.local/share/linuxtoys/nix-gc.sh" ] \
        && grep -qF 'systemd.user.services.nix-gc.Service.ExecStart' \
            "$(_nix_hm_module)" 2>/dev/null \
        || return 1
    if grep -qE '^[[:space:]]*nix\.package[[:space:]]*=' \
        "$(_nix_hm_module)" 2>/dev/null; then
        # Generated modules must not keep nix.settings ownership once the user
        # has their own nix.conf; force a rewrite that merges instead.
        ! _nix_user_nix_conf_is_external
        return $?
    fi
    # With an external user nix.conf, Home Manager does not own nix.package;
    # the required settings are merged into that file directly.
    _nix_user_nix_conf_is_external
}

_nix_ensure_maintenance() {
    nix_is_nixos && return 0
    _nix_write_nix_gc_script || return 1
    nix_maintenance_configured && return 0
    local -a current
    mapfile -t current < <(_nix_module_read_packages home-manager)
    _nix_write_module home-manager "${current[@]}"
}

_nix_write_module() {
    local scope="$1" target content flakes extensions services hardware nvidia offload
    local script render merged
    shift
    if [ "$scope" = "system" ]; then
        if ! _nix_system_paths_resolved; then
            _nix_paths_error system
            return 1
        fi
    elif ! _nix_hm_paths_resolved; then
        _nix_paths_error home-manager
        return 1
    fi
    if [ "$scope" != "system" ] && ! nix_is_nixos; then
        _nix_merge_user_nix_conf || return 1
    fi
    target=$(_nix_module_for_scope "$scope")
    flakes=$(_nix_flakes_module_path "$scope")
    extensions=$(_nix_extensions_module_path "$scope")
    if [ "$scope" != "system" ] && ! nix_is_nixos; then
        _nix_write_nix_gc_script || return 1
    fi
    if [ ! -e "$flakes" ]; then
        _nix_write_file "$flakes" "{ pkgs, ... }:

# LinuxToys replaces this file when Nix flakes are imported.
{
}" || return 1
    fi
    if [ ! -s "$extensions" ]; then
        _nix_write_file "$extensions" \
            "$(_nix_render_empty_extensions "$scope")" || return 1
    fi
    services=$(_nix_services_module_path "$scope")
    if [ ! -s "$services" ]; then
        _nix_write_file "$services" \
            "$(_nix_render_empty_services "$scope")" || return 1
    fi
    if [ "$scope" = "system" ]; then
        hardware=$(_nix_hardware_module_path)
        if [ ! -s "$hardware" ]; then
            _nix_write_file "$hardware" \
                "$(_nix_render_empty_hardware)" || return 1
        fi
    fi
    if [ "$scope" != "system" ] && nix_gpu_supported; then
        nvidia=$(_nix_nvidia_module_path)
        if [ ! -s "$nvidia" ]; then
            _nix_write_file "$nvidia" \
                "$(_nix_render_empty_nvidia)" || return 1
        fi
        offload=$(_nix_gpu_offload_module_path)
        if [ ! -s "$offload" ]; then
            _nix_write_file "$offload" \
                "$(_nix_render_empty_gpu_offload)" || return 1
        fi
    fi
    content=$(_nix_render_module "$scope" "$@")
    # Merge with the previous module instead of replacing it wholesale. This
    # keeps hand-written imports (including flake imports), user package
    # expressions and unrelated options when the generated skeleton changes.
    script=$(_nix_app_script nix_module_cli.py)
    if [ -f "$target" ] && command -v python3 >/dev/null 2>&1 && [ -r "$script" ]; then
        render=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-render.XXXXXX") || return 1
        merged=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-merge.XXXXXX") || {
            rm -f -- "$render"
            return 1
        }
        if ! printf '%s\n' "$content" >"$render" \
            || ! python3 "$script" merge "$target" "$render" "$merged"; then
            rm -f -- "$render" "$merged"
            printf 'Could not merge the LinuxToys Nix module for %s.\n' "$scope" >&2
            return 1
        fi
        rm -f -- "$render"
        if _nix_publish_file "$merged" "$target"; then
            rm -f -- "$merged"
            return 0
        fi
        rm -f -- "$merged"
        return 1
    fi
    _nix_write_file "$target" "$content"
}

# Insert `./<module>` into an existing imports/modules list. If the file has
# neither, the module body opening is used for regular home-manager/NixOS
# configuration files. Flakes without a modules list are never guessed at.
_nix_patch_imports() {
    local path="$1" module="${2:-linuxtoys.nix}" temporary inserted=0
    [ -f "$path" ] || return 1
    grep -qF -- "$module" "$path" && return 0

    temporary=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix.XXXXXX") || return 1
    inserted=0
    if awk -v module="$module" '
        BEGIN { done = 0 }
        {
            if (!done && $0 ~ /(imports|modules)[[:space:]]*=[[:space:]]*\[/) {
                sub(/\[/, "[ ./" module, $0)
                done = 1
            }
            print
        }
        END { exit(done ? 0 : 3) }
    ' "$path" >"$temporary"; then
        inserted=1
    fi
    if [ "$inserted" -eq 0 ]; then
        if [ "$(basename -- "$path")" = "flake.nix" ]; then
            rm -f -- "$temporary"
            return 1
        fi
        if awk -v module="$module" '
            BEGIN { done = 0 }
            {
                print
                if (!done && $0 ~ /^[[:space:]]*\{[[:space:]]*$/) {
                    print "  imports = [ ./" module " ];"
                    done = 1
                }
            }
            END { exit(done ? 0 : 3) }
        ' "$path" >"$temporary"; then
            inserted=1
        fi
        if [ "$inserted" -eq 0 ]; then
            rm -f -- "$temporary"
            return 1
        fi
    fi

    if _nix_publish_file "$temporary" "$path"; then
        return 0
    fi
    rm -f -- "$temporary"
    return 1
}

_nix_create_hm_home() {
    local path="$1" state_version content
    state_version=$("$(_nix_hm_bin)" --version 2>/dev/null \
        | sed -n 's/^\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' | head -n1)
    [ -n "$state_version" ] || state_version="24.05"
    content=$(cat <<EOF
{ config, pkgs, ... }:

{
  home.username = "$USER";
  home.homeDirectory = "$HOME";
  home.stateVersion = "$state_version";
  imports = [ ./linuxtoys.nix ];
}
EOF
)
    _nix_write_file "$path" "$content"
}

_nix_ensure_hm_config() {
    local directory module override
    if ! _nix_hm_paths_resolved; then
        _nix_paths_error home-manager
        return 1
    fi
    directory=$(_nix_hm_dir)
    module=$(_nix_hm_module)
    override=$(_nix_hm_config_file)
    if ! nix_is_nixos; then
        _nix_merge_user_nix_conf || return 1
    fi
    mkdir -p -- "$directory" 2>/dev/null || true
    [ -f "$module" ] || _nix_write_module home-manager || return 1
    _nix_ensure_maintenance || return 1

    if _nix_hm_flake_active; then
        if [ -f "$directory/home.nix" ] \
            && grep -qE '(\./)?home\.nix([^[:alnum:]_.-]|$)' "$directory/flake.nix"; then
            _nix_patch_imports "$directory/home.nix" && return 0
        fi
        if [ -f "$directory/default.nix" ] \
            && grep -qE '(\./)?default\.nix([^[:alnum:]_.-]|$)' "$directory/flake.nix"; then
            _nix_patch_imports "$directory/default.nix" && return 0
        fi
        if [ -n "$override" ] \
            && grep -qF -- "$(basename -- "$override")" "$directory/flake.nix"; then
            _nix_patch_imports "$override" && return 0
        fi
        _nix_patch_imports "$directory/flake.nix" && return 0
        if [ -n "$override" ]; then
            _nix_patch_imports "$override" && return 0
        fi
        if [ -f "$directory/home.nix" ]; then
            _nix_patch_imports "$directory/home.nix" && return 0
        fi
        if [ -f "$directory/default.nix" ]; then
            _nix_patch_imports "$directory/default.nix" && return 0
        fi
        return 1
    fi
    if [ -n "$override" ]; then
        _nix_patch_imports "$override"
        return $?
    fi
    if [ -f "$directory/home.nix" ]; then
        _nix_patch_imports "$directory/home.nix"
        return $?
    fi
    if [ -f "$directory/default.nix" ]; then
        _nix_patch_imports "$directory/default.nix"
        return $?
    fi
    _nix_create_hm_home "$directory/home.nix"
}

_nix_ensure_system_config() {
    local directory module config
    if ! _nix_system_paths_resolved; then
        _nix_paths_error system
        return 1
    fi
    directory=$(_nix_system_dir)
    module=$(_nix_system_module)
    config=$(_nix_system_config_file)
    [ -f "$module" ] || _nix_write_module system || return 1

    if _nix_system_flake_active; then
        if [ -n "$config" ] && [ -f "$config" ] \
            && grep -qE '(\./)?configuration\.nix([^[:alnum:]_.-]|$)' "$directory/flake.nix"; then
            _nix_patch_imports "$config" && return 0
        fi
        _nix_patch_imports "$directory/flake.nix" && return 0
        if [ -n "$config" ] && [ -f "$config" ]; then
            _nix_patch_imports "$config" && return 0
        fi
        return 1
    fi
    if [ -n "$config" ] && [ -f "$config" ]; then
        _nix_patch_imports "$config"
        return $?
    fi
    return 1
}

_nix_ensure_import() {
    case "$1" in
        system) _nix_ensure_system_config ;;
        *) _nix_ensure_hm_config ;;
    esac
}

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

_nix_user_nix_conf() {
    printf '%s\n' "${XDG_CONFIG_HOME:-$HOME/.config}/nix/nix.conf"
}

# True when the user's nix.conf is not one LinuxToys/Home Manager generated.
# Home Manager owns ~/.config/nix/nix.conf only while it is generated from
# nix.settings; an existing hand-written (or symlinked) file must be preserved
# and have our required settings merged into it instead.
_nix_user_nix_conf_is_external() {
    local config line target
    config=$(_nix_user_nix_conf)
    [ -e "$config" ] || [ -L "$config" ] || return 1
    grep -q '^# WARNING: this file is generated from the nix.settings option' \
        "$config" 2>/dev/null && return 1
    if [ -L "$config" ]; then
        target=$(readlink -f -- "$config" 2>/dev/null) || target="$config"
        case "$target" in
            /nix/store/*) return 1 ;;
            *) return 0 ;;
        esac
    fi
    while IFS= read -r line || [ -n "$line" ]; do
        line=${line#"${line%%[![:space:]]*}"}
        line=${line%"${line##*[![:space:]]}"}
        [ -z "$line" ] && continue
        case "$line" in
            \#*) continue ;;
            "extra-experimental-features = nix-command flakes") continue ;;
            *) return 0 ;;
        esac
    done <"$config"
    return 1
}

_nix_append_user_nix_conf() {
    local config="$1" line="$2"
    {
        [ -f "$config" ] && [ -n "$(tail -c1 "$config" 2>/dev/null)" ] && printf '\n'
        printf '%s\n' "$line"
    } >>"$config"
}

# Keep settings LinuxToys depends on in a pre-existing user nix.conf without
# touching any of its other values. This is used instead of Home Manager's
# nix.settings ownership whenever the file already contains user configuration.
_nix_merge_user_nix_conf() {
    local config
    config=$(_nix_user_nix_conf)
    _nix_user_nix_conf_is_external || return 0
    mkdir -p -- "$(dirname -- "$config")" 2>/dev/null || return 1
    if ! grep -qsE '^[[:space:]]*(extra-)?experimental-features[[:space:]]*=.*flakes' "$config" \
        || ! grep -qsE '^[[:space:]]*(extra-)?experimental-features[[:space:]]*=.*nix-command' "$config"; then
        _nix_append_user_nix_conf "$config" \
            "extra-experimental-features = nix-command flakes" || return 1
    fi
    if ! grep -qsE '^[[:space:]]*auto-optimise-store[[:space:]]*=' "$config"; then
        _nix_append_user_nix_conf "$config" "auto-optimise-store = true" || return 1
    fi
    return 0
}

_nix_enable_flakes() {
    local directory config
    directory="${XDG_CONFIG_HOME:-$HOME/.config}/nix"
    config="$directory/nix.conf"
    mkdir -p -- "$directory" || return 1
    if ! grep -qsE '^[[:space:]]*(extra-)?experimental-features[[:space:]]*=.*flakes' "$config" 2>/dev/null; then
        _nix_append_user_nix_conf "$config" \
            "extra-experimental-features = nix-command flakes" || return 1
    fi
    _nix_merge_user_nix_conf || return 1
    nix_flakes_enabled
}

# _nix_enable_flakes creates a regular user nix.conf when flakes are disabled.
# The generated module now manages that path through nix.settings, so a file
# carrying only LinuxToys' flake line is moved aside before the Home Manager
# switch; the generated nix.conf contains the same extra features.
_nix_stash_linux_toys_nix_conf() {
    local config line backup index=1 active=0
    config=$(_nix_user_nix_conf)
    [ -f "$config" ] && [ ! -L "$config" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        line=${line#"${line%%[![:space:]]*}"}
        line=${line%"${line##*[![:space:]]}"}
        [ -z "$line" ] && continue
        case "$line" in
            \#*) continue ;;
            "extra-experimental-features = nix-command flakes") active=1 ;;
            *) return 0 ;;
        esac
    done <"$config"
    ((active)) || return 0
    backup="${config}.linuxtoys-stash"
    while [ -e "$backup" ]; do
        backup="${config}.linuxtoys-stash.$index"
        index=$((index + 1))
    done
    mv -f -- "$config" "$backup" || return 1
    _NIX_HM_NIX_CONF_BACKUP="$backup"
}

_nix_restore_user_nix_conf() {
    local config
    [ -n "${_NIX_HM_NIX_CONF_BACKUP:-}" ] || return 0
    config=$(_nix_user_nix_conf)
    if [ ! -e "$config" ]; then
        mv -f -- "$_NIX_HM_NIX_CONF_BACKUP" "$config" 2>/dev/null || true
    fi
    _NIX_HM_NIX_CONF_BACKUP=""
}

_nix_install_home_manager() {
    local bin
    _nix_path_prepend
    bin=$(_nix_bin) || return 1
    [ -n "$bin" ] || return 1
    # Nix 2.29 renamed `nix profile install` to `add`; newer releases print a
    # deprecation warning for the old spelling, while older releases only know
    # it. Probe the subcommand instead of parsing version strings.
    if "$bin" --extra-experimental-features "nix-command flakes" \
        profile add --help >/dev/null 2>&1; then
        "$bin" --extra-experimental-features "nix-command flakes" \
            profile add nixpkgs#home-manager || return 1
    else
        "$bin" --extra-experimental-features "nix-command flakes" \
            profile install nixpkgs#home-manager || return 1
    fi
    _nix_path_prepend
    nix_home_manager_available
}

nix_setup() {
    local rc=0 answer hm_answer=1 hm_text="" hm_backend=0 system_backend=0 status=0
    if ! nix_available; then
        printf 'Nix is not installed.\n' >&2
        return 1
    fi
    _nix_ensure_daemon_access || return $?
    _nix_resume_pending_dependencies || return $?
    _nix_ensure_host_tools jq git || return $?

    # Remove the legacy host-wide driver exports even if the rest of setup
    # cannot complete; they are what breaks host applications such as KWin.
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" != "1" ] \
        && _nix_gpu_env_polluted; then
        _nix_cleanup_gpu_env \
            || printf 'Warning: could not remove the legacy Nix graphics environment overrides.\n' >&2
    fi

    _nix_ensure_zoneinfo || {
        printf 'Could not create the /etc/zoneinfo compatibility link.\n' >&2
        rc=1
    }

    if ! nix_flakes_enabled; then
        if command -v question >/dev/null 2>&1; then
            question "Enable Nix flakes" \
                "LinuxToys installs Nix packages from nixpkgs and needs flakes. Enable flakes in your user Nix configuration? Declining cancels the Nix setup." \
                420 220 || {
                    printf 'Nix flakes are required to manage Nix packages; Nix setup was cancelled.\n' >&2
                    return 100
                }
        fi
        _nix_enable_flakes || {
            printf 'Could not enable Nix flakes.\n' >&2
            rc=1
        }
    fi
    [ "$rc" -eq 0 ] || return "$rc"

    if ! nix_unfree_enabled; then
        if command -v question >/dev/null 2>&1; then
            if question "Allow unfree Nix packages" \
                "Some applications in nixpkgs are unfree (for example proprietary browsers or media codecs). Allow them in the LinuxToys Nix module?" \
                420 220; then
                answer=1
            else
                answer=0
            fi
        else
            answer=1
        fi
        mkdir -p -- "$(_nix_state_dir)" 2>/dev/null || true
        printf '%s\n' "$answer" >"$(_nix_state_dir)/allow-unfree" 2>/dev/null || true
    else
        mkdir -p -- "$(_nix_state_dir)" 2>/dev/null || true
        printf '1\n' >"$(_nix_state_dir)/allow-unfree" 2>/dev/null || true
    fi

    if ! nix_home_manager_available \
        && { ! nix_is_nixos || _nix_hm_paths_resolved; }; then
        hm_text="Home Manager gives user-level Nix installs their own profile and makes package changes reversible. It is recommended. Install it now?"
        if ! nix_is_nixos; then
            hm_text+=" Declining cancels the Nix setup."
        fi
        hm_answer=1
        if command -v question >/dev/null 2>&1; then
            question "Install Home Manager" "$hm_text" 420 220 || hm_answer=0
        fi
        if [ "$hm_answer" -eq 1 ]; then
            _nix_install_home_manager || {
                if nix_is_nixos; then
                    printf 'Home Manager could not be installed; the NixOS system configuration remains available.\n' >&2
                else
                    printf 'Home Manager could not be installed; Nix packages cannot be managed without it on this distribution.\n' >&2
                fi
            }
            _nix_reload_active_paths
        elif ! nix_is_nixos; then
            printf 'Home Manager is required to manage Nix packages on this distribution; Nix setup was cancelled.\n' >&2
            return 100
        fi
    fi

    if nix_home_manager_available; then
        if _nix_hm_paths_resolved; then
            if _nix_ensure_hm_config; then
                hm_backend=1
                _nix_ensure_gpu_setup || {
                    status=$?
                    if [ "$status" -eq 100 ] && [ "$rc" -eq 0 ]; then
                        rc=100
                    elif [ "$status" -ne 0 ]; then
                        printf 'Could not set up GPU acceleration for Nix packages.\n' >&2
                        rc=1
                    fi
                }
            else
                printf 'Could not integrate the LinuxToys module into the Home Manager configuration.\n' >&2
                rc=1
            fi
        fi
    fi
    if nix_system_available; then
        if _nix_system_paths_resolved; then
            if _nix_ensure_system_config; then
                system_backend=1
            else
                printf 'Could not integrate the LinuxToys module into the NixOS configuration.\n' >&2
                rc=1
            fi
        fi
    fi

    if [ "$hm_backend" -eq 0 ] && [ "$system_backend" -eq 0 ]; then
        if nix_home_manager_available && ! _nix_hm_paths_resolved; then
            _nix_paths_error home-manager
        fi
        if nix_system_available && ! _nix_system_paths_resolved; then
            _nix_paths_error system
        fi
        if nix_is_nixos; then
            printf 'Neither an active Home Manager environment nor a NixOS system configuration could be prepared.\n' >&2
        else
            printf 'Home Manager could not be prepared, so Nix packages cannot be managed on this distribution.\n' >&2
        fi
        rc=1
    fi
    return "$rc"
}

# ---------------------------------------------------------------------------
# Host features that are NixOS options rather than packages
# ---------------------------------------------------------------------------

nix_flatpak_ready() {
    command -v flatpak >/dev/null 2>&1 || return 1
    if nix_is_nixos; then
        # The NixOS option also provides the system helper used by system-scope
        # remotes; a user-profile Flatpak alone is not the full host feature.
        systemctl cat flatpak-system-helper.service >/dev/null 2>&1 || return 1
    fi
}

# NixOS does not install Flatpak through a distro package manager. Enable the
# system option in the LinuxToys module and rebuild once, so both the CLI and
# the system helper/portals work as they do on other distributions.
nix_ensure_flatpak() {
    nix_flatpak_ready && return 0
    nix_is_nixos || return 1
    nix_available || return 1
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ]; then
        printf 'Skipping NixOS Flatpak enablement (dry run).\n'
        return 0
    fi
    _nix_mark_feature flatpak || return 1
    _nix_git_begin "enable NixOS Flatpak"
    _nix_ensure_system_config || { _nix_git_rollback; return 1; }
    _nix_rewrite_module system || { _nix_git_rollback; return 1; }
    _nix_rebuild system || { _nix_git_rollback; return 1; }
    _nix_git_clear
    hash -r 2>/dev/null || true
    nix_flatpak_ready
}

nix_appimage_ready() {
    command -v appimage-run >/dev/null 2>&1 || return 1
    # NixOS 24.05 registered one handler named 'appimage'; newer nixpkgs
    # registers separate handlers for AppImage type 1 and type 2 archives
    # ('appimage_type_1' / 'appimage_type_2'). Accept any enabled handler whose
    # name starts with appimage.
    local handler
    for handler in /proc/sys/fs/binfmt_misc/appimage*; do
        [ -r "$handler" ] || continue
        grep -qx 'enabled' "$handler" 2>/dev/null && return 0
    done
    return 1
}

# AppImages run through appimage-run via binfmt on NixOS. The registration is a
# system option, so enable it in the LinuxToys module once and rebuild.
nix_ensure_appimage() {
    nix_appimage_ready && return 0
    nix_is_nixos || return 1
    nix_available || return 1
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ]; then
        printf 'Skipping NixOS AppImage enablement (dry run).\n'
        return 0
    fi
    _nix_mark_feature appimage || return 1
    _nix_git_begin "enable NixOS AppImage"
    _nix_ensure_system_config || { _nix_git_rollback; return 1; }
    _nix_rewrite_module system || { _nix_git_rollback; return 1; }
    _nix_rebuild system || { _nix_git_rollback; return 1; }
    _nix_git_clear
    hash -r 2>/dev/null || true
    nix_appimage_ready
}

# Install a repository listing that ships a flake as its NixOS source. The
# default package is selected (a single unambiguous package output), imported
# through the declarative flake state and applied in one rebuild.
nix_install_repo_flake() {
    local reference="$1" name="${2:-}" scope="" apply_script rc
    [ -n "$reference" ] || {
        printf 'No flake reference was provided.\n' >&2
        return 1
    }
    nix_available || {
        printf 'Nix is not installed.\n' >&2
        return 1
    }
    _nix_ensure_daemon_access || return $?
    _nix_ensure_host_tools jq git || return $?
    if ! nix_flakes_enabled; then
        _nix_enable_flakes || {
            printf 'Could not enable Nix flakes.\n' >&2
            return 1
        }
    fi
    if nix_is_nixos; then
        scope="system"
    fi
    printf 'Inspecting the flake and preparing its default package...\n'
    apply_script=$(python3 "$SCRIPT_DIR/app/nix_flake_cli.py" \
        install-default "$reference" "$scope" "$name") || return 1
    [ -n "$apply_script" ] || {
        printf 'Could not prepare the flake installation.\n' >&2
        return 1
    }
    printf 'Applying the Nix configuration...\n'
    SCRIPT_DIR="$SCRIPT_DIR" bash "$apply_script"
    rc=$?
    rm -f -- "$apply_script"
    return "$rc"
}

# ---------------------------------------------------------------------------
# Apply queued operations
# ---------------------------------------------------------------------------

_nix_rebuild() {
    local scope="$1" directory rc system_config hm_config hm_bin nixpkgs_path nix_path
    local -a hm_command hm_env current
    _nix_path_prepend
    _NIX_GPU_SETUP_ATTEMPTED=0
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" = "1" ]; then
        printf 'Skipping %s rebuild (dry run).\n' "$scope"
        return 0
    fi
    _nix_ensure_daemon_access || return $?
    if [ "$scope" = "system" ]; then
        if ! _nix_system_paths_resolved; then
            _nix_paths_error system
            return 1
        fi
        directory=$(_nix_system_dir)
        system_config=$(_nix_system_config_file)
        # The generated LinuxToys module may import a flake module, so the
        # elevated rebuild needs flakes even when the user runs nixos-rebuild
        # without --flake.
        local nix_config="${NIX_CONFIG:+$NIX_CONFIG$'\n'}extra-experimental-features = nix-command flakes"
        if _nix_system_flake_active; then
            sudo_ env NIX_CONFIG="$nix_config" \
                nixos-rebuild switch --flake "$directory"
        elif [ -n "$system_config" ]; then
            sudo_ env NIX_CONFIG="$nix_config" \
                nixos-rebuild switch -I "nixos-config=$system_config"
        else
            printf 'No NixOS configuration found in %s.\n' "$directory" >&2
            return 1
        fi
        return $?
    fi

    if ! _nix_hm_paths_resolved; then
        _nix_paths_error home-manager
        return 1
    fi
    # A missing executable must fail here, with a clear message: building the
    # command array around an empty _nix_hm_bin used to execute an empty
    # command ("line N: : command not found") instead of reporting the cause.
    hm_bin=$(_nix_hm_bin) || {
        printf 'Home Manager is not installed or its profile is not on PATH; cannot rebuild the home-manager scope. Run the Nix subsystem setup and retry.\n' >&2
        return 1
    }
    # A generated GPU module from an older LinuxToys release can make the whole
    # Home Manager evaluation recurse. Rewrite it before any switch (package
    # install, update, flake import) so users are not stuck until they rerun
    # setup by hand.
    if nix_gpu_supported; then
        _nix_migrate_gpu_modules || return 1
    fi
    if ! nix_gpu_supported && _nix_gpu_module_obsolete; then
        _nix_rewrite_module "$scope" || return 1
    fi
    # Older generated modules predate the base genericLinux target that
    # publishes the Home Manager profile's menu entries and icons. Upgrade them
    # before the switch so already-installed Nix apps become discoverable.
    if ! nix_is_nixos && ! _nix_generic_linux_configured; then
        _nix_rewrite_module "$scope" || return 1
    fi
    directory=$(_nix_hm_dir)
    hm_config=$(_nix_hm_config_file)
    export NIX_CONFIG="${NIX_CONFIG:+$NIX_CONFIG$'\n'}extra-experimental-features = nix-command flakes"
    if _nix_hm_flake_active; then
        hm_command=("$hm_bin" switch --flake "$directory")
    else
        # Classic mode still evaluates home-manager's own `import <nixpkgs>`.
        # Supply that search-path entry explicitly; a flake-installed Home
        # Manager does not come with a nixpkgs channel.
        nixpkgs_path=$(_nix_nixpkgs_path) || {
            printf 'Could not find a nixpkgs source for the classic Home Manager configuration. Add a nixpkgs channel or set NIX_PATH.\n' >&2
            return 1
        }
        nix_path="nixpkgs=$nixpkgs_path"
        [ -n "${NIX_PATH:-}" ] && nix_path="$nix_path:$NIX_PATH"
        hm_env=(env "NIX_PATH=$nix_path")
        if [ -n "$hm_config" ]; then
            hm_command=("${hm_env[@]}" "$hm_bin" switch -f "$hm_config")
        elif [ -f "$directory/home.nix" ]; then
            hm_command=("${hm_env[@]}" "$hm_bin" switch -f "$directory/home.nix")
        elif [ -f "$directory/default.nix" ]; then
            hm_command=("${hm_env[@]}" "$hm_bin" switch -f "$directory/default.nix")
        else
            printf 'No Home Manager configuration found in %s.\n' "$directory" >&2
            return 1
        fi
    fi
    _NIX_HM_NIX_CONF_BACKUP=""
    if ! nix_is_nixos; then
        if [ -f "$(_nix_hm_module)" ]; then
            # A module generated before nix.package was added would abort the
            # switch; refresh it here so update-only/rebuild-only paths recover.
            if ! nix_maintenance_configured; then
                mapfile -t current < <(_nix_module_read_packages home-manager)
                _nix_write_module home-manager "${current[@]}" || return 1
            fi
            _nix_stash_linux_toys_nix_conf || true
            _nix_merge_user_nix_conf || true
        fi
    fi
    _nix_run_home_manager_switch "${hm_command[@]}"
    rc=$?
    if [ "$rc" -ne 0 ]; then
        _nix_restore_user_nix_conf
    fi
    if [ "$rc" -eq 0 ] && ! nix_gpu_supported && _nix_gpu_setup_obsolete; then
        _nix_cleanup_obsolete_gpu_setup \
            || printf 'Warning: could not remove the obsolete non-NixOS Nix GPU integration.\n' >&2
    fi
    return "$rc"
}

_nix_channel_bin() {
    _nix_path_prepend
    command -v nix-channel 2>/dev/null || {
        local nix candidate
        nix=$(_nix_bin) || return 1
        candidate="$(dirname -- "$nix")/nix-channel"
        [ -x "$candidate" ] && printf '%s\n' "$candidate"
    }
}

_nix_update_flake() {
    local directory="$1" elevated="$2" bin nix_config
    bin=$(_nix_bin) || return 1
    nix_config="${NIX_CONFIG:+$NIX_CONFIG$'\n'}extra-experimental-features = nix-command flakes"
    if [ "$elevated" = "sudo" ]; then
        ( cd "$directory" \
            && sudo_ env NIX_CONFIG="$nix_config" \
                "$bin" --extra-experimental-features "nix-command flakes" flake update )
    else
        ( cd "$directory" \
            && env NIX_CONFIG="$nix_config" \
                "$bin" --extra-experimental-features "nix-command flakes" flake update )
    fi
}

_nix_update_channels() {
    local elevated="$1" channel
    channel=$(_nix_channel_bin) || return 1
    if [ "$elevated" = "sudo" ]; then
        sudo_ "$channel" --update
    else
        "$channel" --update
    fi
}

# Update the Nix package sources used by the generated LinuxToys modules.
# Flake configurations refresh their locked inputs; classic configurations use
# channels. The subsequent rebuild goes through _nix_rebuild so Home Manager's
# GPU-driver warning is captured and the non-NixOS setup is refreshed.
nix_update() {
    nix_available || return 0
    _nix_ensure_daemon_access || return $?
    _nix_ensure_host_tools jq git || return $?
    local rc=0 directory elevated hm_config
    # Remove the legacy host-wide driver exports before any rebuild: they are
    # what made host applications such as KWin load the Nix driver copy.
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" != "1" ] \
        && _nix_gpu_env_polluted; then
        _nix_cleanup_gpu_env || rc=1
    fi
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" != "1" ] \
        && ! nix_gpu_supported && _nix_gpu_setup_obsolete; then
        _nix_repair_obsolete_gpu_setup \
            || printf 'Warning: could not remove the obsolete non-NixOS Nix GPU integration.\n' >&2
    fi
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" != "1" ] \
        && nix_gpu_supported && nix_gpu_configured; then
        _nix_install_gpu_boot_service || true
    fi
    if nix_system_available \
        && _nix_system_paths_resolved \
        && { [ "$(id -u)" -eq 0 ] || [ "${UPD_SERVICE:-0}" != "1" ]; }; then
        directory=$(_nix_system_dir)
        elevated=""
        [ "$(id -u)" -ne 0 ] && elevated="sudo"
        if _nix_system_flake_active; then
            _nix_update_flake "$directory" "$elevated" || rc=1
        else
            _nix_update_channels "$elevated" || rc=1
        fi
        _nix_rebuild system || rc=1
    fi

    hm_config=$(_nix_hm_config_file)
    directory=$(_nix_hm_dir)
    if nix_home_manager_available \
        && _nix_hm_paths_resolved \
        && [ "$(id -u)" -ne 0 ] \
        && { _nix_hm_flake_active || [ -n "$hm_config" ] \
            || [ -f "$directory/home.nix" ] || [ -f "$directory/default.nix" ]; }; then
        if _nix_hm_flake_active; then
            _nix_update_flake "$directory" "" || rc=1
        else
            _nix_update_channels "" || rc=1
        fi
        _nix_rebuild home-manager || rc=1
        if nix_gpu_supported \
            && nix_gpu_configured \
            && [ "${_NIX_GPU_SETUP_ATTEMPTED:-0}" -eq 0 ] \
            && ! nix_gpu_setup_ready; then
            _nix_ensure_gpu_setup || rc=1
        fi
        if nix_gpu32_supported; then
            _nix_ensure_gpu32_setup refresh || rc=1
        fi
    fi
    return "$rc"
}

_nix_sync_registry() {
    local temporary scope attr
    temporary=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-registry.XXXXXX") || return 1
    for scope in home-manager system; do
        while IFS= read -r attr; do
            [ -n "$attr" ] && printf '%s\t%s\n' "$attr" "$scope" >>"$temporary"
        done < <(_nix_module_read_packages "$scope")
        while IFS= read -r attr; do
            [ -n "$attr" ] && printf '%s\t%s\n' "$attr" "$scope" >>"$temporary"
        done < <(_nix_extension_hosts "$scope")
        while IFS= read -r attr; do
            [ -n "$attr" ] && printf '%s\t%s\n' "$attr" "$scope" >>"$temporary"
        done < <(_nix_service_names "$scope")
    done
    if python3 "$SCRIPT_DIR/app/nix_registry.py" sync "$temporary"; then
        rm -f -- "$temporary"
        return 0
    fi
    rm -f -- "$temporary"
    return 1
}

_nix_link_flakes_module() {
    local scope="$1"
    local -a current
    mapfile -t current < <(_nix_module_read_packages "$scope")
    _nix_write_module "$scope" "${current[@]}"
}

_nix_flake_cli() {
    python3 "$SCRIPT_DIR/app/nix_flake_cli.py" "$@"
}

_nix_sync_flake_registry() {
    command -v python3 >/dev/null 2>&1 || return 1
    _nix_flake_cli sync-registry "$@" >/dev/null
}

_nix_cleanup_flake_wrappers() {
    command -v python3 >/dev/null 2>&1 || return 1
    _nix_flake_cli cleanup-wrappers >/dev/null
}

# Publish one generated flakes module, link it from the LinuxToys module and
# rebuild that scope. The caller has already ensured the flake/config exists.
_nix_apply_flake_module() {
    local scope="$1" module_source="$2" target
    case "$scope" in
        system|home-manager) ;;
        *)
            printf 'Invalid flake install scope: %s\n' "$scope" >&2
            return 1
            ;;
    esac
    [ -s "$module_source" ] || {
        printf 'The flake module is empty or missing.\n' >&2
        return 1
    }
    _nix_git_begin "apply Nix flakes ($scope)"
    if ! _nix_ensure_import "$scope"; then
        printf 'Could not integrate the LinuxToys Nix module for %s.\n' "$scope" >&2
        _nix_git_rollback
        return 1
    fi
    target=$(_nix_flakes_module_path "$scope")
    if ! _nix_publish_file "$module_source" "$target"; then
        printf 'Could not write the imported flake module.\n' >&2
        _nix_git_rollback
        return 1
    fi
    if ! _nix_link_flakes_module "$scope"; then
        printf 'Could not link the flake module into the LinuxToys Nix module.\n' >&2
        _nix_git_rollback
        return 1
    fi
    if ! _nix_rebuild "$scope"; then
        _nix_git_rollback
        return 1
    fi
    _nix_git_clear
}

nix_import_flake_module() {
    local scope="$1" module_source="$2" flake_source="$3"
    local directory flake
    case "$scope" in
        system|home-manager) ;;
        *)
            printf 'Invalid flake install scope: %s\n' "$scope" >&2
            return 1
            ;;
    esac
    [ -s "$module_source" ] || {
        printf 'The flake module is empty or missing.\n' >&2
        return 1
    }
    nix_available || {
        printf 'Nix is not installed.\n' >&2
        return 1
    }
    _nix_ensure_daemon_access || return $?
    _nix_ensure_host_tools jq git || return $?
    if ! nix_flakes_enabled; then
        _nix_enable_flakes || {
            printf 'Could not enable Nix flakes.\n' >&2
            return 1
        }
    fi

    if [ "$scope" = "system" ]; then
        nix_system_available || {
            printf 'The NixOS system configuration is not available.\n' >&2
            return 1
        }
        if ! _nix_ensure_system_config; then
            printf 'Could not integrate the LinuxToys Nix module into the system configuration.\n' >&2
            return 1
        fi
        directory=$(_nix_system_dir)
        flake="$directory/flake.nix"
        if [ ! -f "$flake" ]; then
            if [ ! -s "$flake_source" ] || ! _nix_publish_file "$flake_source" "$flake"; then
                printf 'Could not create the NixOS flake configuration.\n' >&2
                return 1
            fi
            _nix_record_generated_flake system "$directory" \
                "$(_nix_system_config_file)" "$(_nix_system_module)"
        else
            rm -f -- "$flake_source" 2>/dev/null || true
        fi
        _nix_apply_flake_module system "$module_source" || return $?
        _nix_sync_flake_registry || printf 'Warning: could not update the Nix flake Action Registry entries.\n' >&2
        _nix_cleanup_flake_wrappers || printf 'Warning: could not clean up unused Nix flake wrappers.\n' >&2
        return 0
    fi

    nix_home_manager_available || {
        printf 'Home Manager is not installed; choose the system scope instead.\n' >&2
        return 1
    }
    if ! _nix_ensure_hm_config; then
        printf 'Could not integrate the LinuxToys Nix module into the Home Manager configuration.\n' >&2
        return 1
    fi
    directory=$(_nix_hm_dir)
    flake="$directory/flake.nix"
    if [ ! -f "$flake" ]; then
        if [ ! -s "$flake_source" ] || ! _nix_publish_file "$flake_source" "$flake"; then
            printf 'Could not create the Home Manager flake configuration.\n' >&2
            return 1
        fi
        _nix_record_generated_flake home-manager "$directory" \
            "$(_nix_hm_config_file)" "$(_nix_hm_module)"
    else
        rm -f -- "$flake_source" 2>/dev/null || true
    fi
    _nix_apply_flake_module home-manager "$module_source" || return $?
    _nix_sync_flake_registry || printf 'Warning: could not update the Nix flake Action Registry entries.\n' >&2
    _nix_cleanup_flake_wrappers || printf 'Warning: could not clean up unused Nix flake wrappers.\n' >&2
    return 0
}

# Remove imported flakes by encoded state id. The Python bridge removes only
# those state records, renders the remaining module per affected scope and
# cleans wrapper trees that are no longer referenced. Registry operations for
# the removed ids are retired only after every affected scope rebuilds.
nix_remove_flakes() {
    local line scope module_source failed=0 output
    local -a ids=("$@") outputs
    (($#)) || {
        printf 'No imported Nix flake was selected.\n' >&2
        return 1
    }
    nix_available || {
        printf 'Nix is not installed.\n' >&2
        return 1
    }
    _nix_ensure_daemon_access || return $?
    _nix_ensure_jq || return $?
    if ! nix_flakes_enabled; then
        _nix_enable_flakes || {
            printf 'Could not enable Nix flakes.\n' >&2
            return 1
        }
    fi
    output=$(_nix_flake_cli remove "${ids[@]}") || {
        printf 'Could not remove the imported Nix flake.\n' >&2
        return 1
    }
    if [ -z "$output" ]; then
        printf 'Could not determine which Nix module to rebuild for the removed flake.\n' >&2
        return 1
    fi
    mapfile -t outputs <<<"$output"
    for line in "${outputs[@]}"; do
        [ -n "$line" ] || continue
        IFS=$'\t' read -r scope module_source <<<"$line"
        case "$scope" in
            system|home-manager) ;;
            *)
                printf 'Invalid flake install scope: %s\n' "$scope" >&2
                [ -n "$module_source" ] && rm -f -- "$module_source"
                failed=1
                continue
                ;;
        esac
        if ! _nix_apply_flake_module "$scope" "$module_source"; then
            printf 'The %s Nix rebuild failed. The imported flake was not fully removed.\n' "$scope" >&2
            rm -f -- "$module_source" 2>/dev/null || true
            failed=1
            continue
        fi
        rm -f -- "$module_source" 2>/dev/null || true
    done
    if [ "$failed" -eq 0 ]; then
        _nix_sync_flake_registry --removed "${ids[@]}" \
            || printf 'Warning: could not update the Nix flake Action Registry entries.\n' >&2
        _nix_cleanup_flake_wrappers \
            || printf 'Warning: could not clean up unused Nix flake wrappers.\n' >&2
    fi
    return "$failed"
}

nix_subsystem_ensure() {
    local hm_backend=0 system_backend=0 status=0
    nix_available || return 1
    _nix_ensure_daemon_access || return $?
    _nix_resume_pending_dependencies || return $?
    _nix_ensure_host_tools jq git || return $?
    if [ "${LINUXTOYS_NIX_DRY_RUN:-0}" != "1" ] \
        && _nix_gpu_env_polluted; then
        _nix_cleanup_gpu_env \
            || printf 'Warning: could not remove the legacy Nix graphics environment overrides.\n' >&2
    fi
    _nix_path_prepend
    if ! nix_flakes_enabled; then
        _nix_enable_flakes || return 1
    fi
    _nix_ensure_zoneinfo \
        || printf 'Warning: could not create the /etc/zoneinfo compatibility link.\n' >&2
    mkdir -p -- "$(_nix_state_dir)" 2>/dev/null || true
    printf '1\n' >"$(_nix_state_dir)/allow-unfree" 2>/dev/null || true
    if ! nix_home_manager_available \
        && { ! nix_is_nixos || _nix_hm_paths_resolved; }; then
        _nix_install_home_manager || return 1
        _nix_reload_active_paths
    fi
    if nix_home_manager_available && _nix_hm_paths_resolved; then
        _nix_ensure_hm_config || return 1
        hm_backend=1
    fi
    if nix_system_available && _nix_system_paths_resolved; then
        _nix_ensure_system_config || return 1
        system_backend=1
    fi
    if [ "$hm_backend" -eq 0 ] && [ "$system_backend" -eq 0 ]; then
        if nix_home_manager_available && ! _nix_hm_paths_resolved; then
            _nix_paths_error home-manager
        fi
        if nix_system_available && ! _nix_system_paths_resolved; then
            _nix_paths_error system
        fi
        if nix_is_nixos; then
            printf 'Neither an active Home Manager environment nor a NixOS system configuration is available.\n' >&2
        else
            printf 'Home Manager is not available, so Nix packages cannot be managed on this distribution.\n' >&2
        fi
        return 1
    fi
    if [ "$hm_backend" -eq 1 ]; then
        _nix_ensure_gpu_setup || {
            status=$?
            if [ "$status" -eq 100 ]; then
                return 100
            fi
            printf 'Warning: could not set up GPU acceleration for Nix packages.\n' >&2
        }
    fi
    _nix_warn_missing_gbm_backends || true
    return 0
}

# Install one or more packages through the Nix subsystem.
# Usage: nix_install_packages [--scope home-manager|system] ATTR...
# The packages enter the persistent queue, the subsystem is prepared
# non-interactively, and the normal declarative apply pass writes the module
# and rebuilds the scope. Failed applies keep their operations queued.
# Script targets are explicit, so a stale catalog snapshot does not refuse
# them; the real nixpkgs evaluation at build time is authoritative.
nix_install_packages() {
    local scope="home-manager" attr queue_script
    local -a attrs=()
    while (($# > 0)); do
        case "$1" in
            --scope)
                (($# >= 2)) || {
                    printf 'Missing scope after --scope.\n' >&2
                    return 1
                }
                scope="$2"
                shift 2
                ;;
            --scope=*)
                scope="${1#*=}"
                shift
                ;;
            --)
                shift
                attrs+=("$@")
                break
                ;;
            -*)
                printf 'Unknown option: %s\n' "$1" >&2
                return 1
                ;;
            *)
                attrs+=("$1")
                shift
                ;;
        esac
    done
    ((${#attrs[@]})) || {
        printf 'No Nix package was provided.\n' >&2
        return 1
    }
    case "$scope" in
        home-manager|system) ;;
        *)
            printf 'Invalid Nix install scope: %s\n' "$scope" >&2
            return 1
            ;;
    esac
    if [ "$scope" = "system" ] && ! nix_is_nixos; then
        printf 'The system Nix scope is only available on NixOS.\n' >&2
        return 1
    fi
    nix_available || {
        printf 'Nix is not installed.\n' >&2
        return 1
    }
    _nix_ensure_daemon_access || return $?
    command -v python3 >/dev/null 2>&1 || {
        printf 'python3 is required to queue Nix packages.\n' >&2
        return 1
    }
    queue_script=$(_nix_app_script nix_queue_cli.py)
    [ -r "$queue_script" ] || {
        printf 'The Nix queue helper is not available.\n' >&2
        return 1
    }
    for attr in "${attrs[@]}"; do
        _nix_valid_attr "$attr" || {
            printf 'Invalid Nix package name: %s\n' "$attr" >&2
            return 1
        }
        python3 "$queue_script" add-package --allow-uncatalogued \
            "$attr" "$scope" >/dev/null || return 1
    done
    # A non-zero setup status (including 100, reboot required) leaves the
    # queued install pending for the next apply after the prerequisite is met.
    nix_subsystem_ensure || return $?
    nix_apply_operations
}

nix_remove_packages() {
    local scope attr target current_count changed=0
    local extension_module extension_render extension_changed main_changed
    local service_module service_render service_changed
    local hardware_module hardware_render hardware_changed
    local -a current kept extension_remove service_remove hardware_remove
    local -A remove_targets=()
    (($#)) || return 1
    for target in "$@"; do
        _nix_valid_attr "$target" && remove_targets["$target"]=1
    done
    ((${#remove_targets[@]})) || return 1
    _nix_ensure_daemon_access || return $?
    _nix_ensure_jq || return $?
    for scope in home-manager system; do
        if [ "$scope" = "system" ]; then
            nix_is_nixos && _nix_system_paths_resolved || continue
        else
            _nix_hm_paths_resolved || continue
        fi
        mapfile -t current < <(_nix_module_read_packages "$scope")
        current_count=${#current[@]}
        kept=()
        for attr in "${current[@]}"; do
            [ -n "${remove_targets[$attr]:-}" ] || kept+=("$attr")
        done
        main_changed=0
        ((${#kept[@]} != current_count)) && main_changed=1

        # A package wrapped with extensions lives in the extension module, not
        # the plain package list; removing it must drop that selection too.
        extension_remove=()
        while IFS= read -r attr; do
            [ -n "$attr" ] || continue
            [ -n "${remove_targets[$attr]:-}" ] && extension_remove+=("$attr")
        done < <(_nix_extension_hosts "$scope")
        extension_changed=0
        ((${#extension_remove[@]})) && extension_changed=1

        # A service attribute lives in the service module; enabling it also
        # installed its package, so removal must drop the service selection.
        service_remove=()
        while IFS= read -r attr; do
            [ -n "$attr" ] || continue
            [ -n "${remove_targets[$attr]:-}" ] && service_remove+=("$attr")
        done < <(_nix_service_names "$scope")
        service_changed=0
        ((${#service_remove[@]})) && service_changed=1

        # Hardware selections live in the generated system hardware module.
        hardware_remove=()
        if [ "$scope" = "system" ]; then
            while IFS= read -r attr; do
                [ -n "$attr" ] || continue
                [ -n "${remove_targets[$attr]:-}" ] && hardware_remove+=("$attr")
            done < <(_nix_hardware_names)
        fi
        hardware_changed=0
        ((${#hardware_remove[@]})) && hardware_changed=1
        [ "$main_changed" -eq 1 ] || [ "$extension_changed" -eq 1 ] \
            || [ "$service_changed" -eq 1 ] || [ "$hardware_changed" -eq 1 ] || continue
        _nix_git_begin "remove Nix packages ($scope)"

        if [ "$extension_changed" -eq 1 ]; then
            extension_module=$(_nix_extensions_module_path "$scope")
            extension_render=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-extensions.XXXXXX") || {
                _nix_git_rollback
                return 1
            }
            if ! _nix_extensions_cli remove-hosts "$scope" \
                "$extension_module" "$extension_render" "${extension_remove[@]}" >/dev/null; then
                printf 'Could not remove the Nix extension selection for %s.\n' "$scope" >&2
                rm -f -- "$extension_render"
                _nix_git_rollback
                return 1
            fi
            if ! _nix_publish_file "$extension_render" "$extension_module"; then
                printf 'Could not write the Nix extensions module for %s.\n' "$scope" >&2
                rm -f -- "$extension_render"
                _nix_git_rollback
                return 1
            fi
        fi
        if [ "$service_changed" -eq 1 ]; then
            service_module=$(_nix_services_module_path "$scope")
            service_render=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-services.XXXXXX") || {
                _nix_git_rollback
                return 1
            }
            if ! _nix_services_cli remove "$scope" \
                "$service_module" "$service_render" "${service_remove[@]}" >/dev/null; then
                printf 'Could not remove the Nix service selection for %s.\n' "$scope" >&2
                rm -f -- "$service_render"
                _nix_git_rollback
                return 1
            fi
            if ! _nix_publish_file "$service_render" "$service_module"; then
                printf 'Could not write the Nix services module for %s.\n' "$scope" >&2
                rm -f -- "$service_render"
                _nix_git_rollback
                return 1
            fi
        fi
        if [ "$hardware_changed" -eq 1 ]; then
            hardware_module=$(_nix_hardware_module_path)
            hardware_render=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-hardware.XXXXXX") || {
                _nix_git_rollback
                return 1
            }
            if ! _nix_hardware_cli remove \
                "$hardware_module" "$hardware_render" "${hardware_remove[@]}" >/dev/null; then
                printf 'Could not remove the Nix hardware selection.\n' >&2
                rm -f -- "$hardware_render"
                _nix_git_rollback
                return 1
            fi
            if ! _nix_publish_file "$hardware_render" "$hardware_module"; then
                printf 'Could not write the Nix hardware module.\n' >&2
                rm -f -- "$hardware_render"
                _nix_git_rollback
                return 1
            fi
        fi
        if [ "$main_changed" -eq 1 ] || [ "$extension_changed" -eq 1 ] \
            || [ "$service_changed" -eq 1 ] || [ "$hardware_changed" -eq 1 ]; then
            # Rewriting the main module always runs the extension/service host
            # filter and re-adds the generated module imports, so a legacy
            # module is upgraded even when only a selection was removed.
            if ! _nix_write_module "$scope" "${kept[@]}"; then
                printf 'Could not write the LinuxToys Nix module for %s.\n' "$scope" >&2
                _nix_git_rollback
                return 1
            fi
        fi
        if ! _nix_ensure_import "$scope"; then
            _nix_git_rollback
            return 1
        fi
        if ! _nix_rebuild "$scope"; then
            printf 'The %s Nix rebuild failed. The package was kept installed.\n' "$scope" >&2
            _nix_git_rollback
            return 1
        fi
        _nix_git_clear
        changed=1
    done
    (($changed)) || {
        printf 'No LinuxToys-managed Nix package matched (already absent): %s\n' "$*" >&2
        return 0
    }
    _nix_sync_registry || printf 'Warning: could not update the Nix Action Registry entries.\n' >&2
    return 0
}

nix_import_manifest() {
    local json="$1" scope attr json_key failed=0 bundle=""
    local ext_source service_source hardware_source ext_module service_module hardware_module flake_module
    local ext_output service_output hardware_output flake_output
    local ext_count=0 service_count=0 hardware_count=0 flake_count=0 flake_applied=0
    local -a current incoming merged
    [ -s "$json" ] || {
        printf 'The Nix manifest package file is empty or missing.\n' >&2
        return 1
    }
    _nix_ensure_host_tools jq git || {
        printf 'jq and git are required to import Nix manifest packages.\n' >&2
        return 1
    }
    bundle=$(jq -r '.bundle // empty' "$json" 2>/dev/null) || bundle=""
    nix_subsystem_ensure || {
        printf 'The Nix subsystem could not be prepared.\n' >&2
        return 1
    }

    for scope in home-manager system; do
        incoming=()
        json_key="$scope"
        [ "$scope" = "home-manager" ] && json_key="home"
        while IFS= read -r attr; do
            [ -n "$attr" ] || continue
            if ! _nix_valid_attr "$attr"; then
                printf 'Refusing invalid Nix package name: %s\n' "$attr" >&2
                return 1
            fi
            incoming+=("$attr")
        done < <(jq -r --arg scope "$json_key" '.[$scope][]? // empty' "$json")

        ext_source=""
        service_source=""
        hardware_source=""
        ext_count=0
        service_count=0
        hardware_count=0
        flake_count=0
        if [ -n "$bundle" ]; then
            ext_source="$bundle/$(_nix_extensions_import_name "$scope")"
            service_source="$bundle/$(_nix_services_import_name "$scope")"
            if [ -f "$ext_source" ]; then
                ext_count=$(_nix_extensions_cli hosts "$ext_source" \
                    2>/dev/null | grep -c . || true)
            fi
            if [ -f "$service_source" ]; then
                service_count=$(_nix_services_cli services "$service_source" \
                    2>/dev/null | grep -c . || true)
            fi
            if [ "$scope" = "system" ]; then
                hardware_source="$bundle/$(_nix_hardware_import_name)"
                if [ -f "$hardware_source" ]; then
                    hardware_count=$(_nix_hardware_cli hardware "$hardware_source" \
                        2>/dev/null | grep -c . || true)
                fi
            fi
            if [ -f "$bundle/meta.json" ]; then
                flake_count=$(jq -r --arg scope "$scope" \
                    '(.flakes[$scope] // []) | length' "$bundle/meta.json" \
                    2>/dev/null) || flake_count=0
            fi
        fi

        if ((${#incoming[@]} == 0)) && [ "$ext_count" -eq 0 ] \
            && [ "$service_count" -eq 0 ] && [ "$hardware_count" -eq 0 ] \
            && [ "$flake_count" -eq 0 ]; then
            continue
        fi
        if [ "$scope" = "system" ] && ! nix_is_nixos; then
            printf 'Warning: system-level Nix packages/features from this manifest require NixOS; skipped.\n' >&2
            continue
        fi
        if [ "$scope" = "system" ] && ! _nix_system_paths_resolved; then
            _nix_paths_error system
            failed=1
            continue
        elif [ "$scope" != "system" ] && ! _nix_hm_paths_resolved; then
            _nix_paths_error home-manager
            failed=1
            continue
        fi

        mapfile -t current < <(_nix_module_read_packages "$scope")
        merged=("${current[@]}" "${incoming[@]}")
        mapfile -t merged < <(printf '%s\n' "${merged[@]}" | sed '/^$/d' | sort -u)
        _nix_git_begin "import Nix manifest ($scope)"

        if [ "$ext_count" -gt 0 ]; then
            ext_module=$(_nix_extensions_module_path "$scope")
            ext_output=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-extensions.XXXXXX") || {
                _nix_git_rollback
                failed=1
                continue
            }
            if ! _nix_extensions_cli merge "$scope" "$ext_source" \
                "$ext_module" "$ext_output"; then
                printf 'Could not merge the manifest Nix extensions for %s.\n' "$scope" >&2
                rm -f -- "$ext_output"
                _nix_git_rollback
                failed=1
                continue
            fi
            if ! _nix_publish_file "$ext_output" "$ext_module"; then
                printf 'Could not write the Nix extensions module for %s.\n' "$scope" >&2
                rm -f -- "$ext_output"
                _nix_git_rollback
                failed=1
                continue
            fi
        fi

        if [ "$service_count" -gt 0 ]; then
            service_module=$(_nix_services_module_path "$scope")
            service_output=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-services.XXXXXX") || {
                _nix_git_rollback
                failed=1
                continue
            }
            if ! _nix_services_cli merge "$scope" "$service_source" \
                "$service_module" "$service_output"; then
                printf 'Could not merge the manifest Nix services for %s.\n' "$scope" >&2
                rm -f -- "$service_output"
                _nix_git_rollback
                failed=1
                continue
            fi
            if ! _nix_publish_file "$service_output" "$service_module"; then
                printf 'Could not write the Nix services module for %s.\n' "$scope" >&2
                rm -f -- "$service_output"
                _nix_git_rollback
                failed=1
                continue
            fi
        fi

        if [ "$hardware_count" -gt 0 ]; then
            hardware_module=$(_nix_hardware_module_path)
            hardware_output=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-hardware.XXXXXX") || {
                _nix_git_rollback
                failed=1
                continue
            }
            if ! _nix_hardware_cli merge "$hardware_source" \
                "$hardware_module" "$hardware_output"; then
                printf 'Could not merge the manifest Nix hardware.\n' >&2
                rm -f -- "$hardware_output"
                _nix_git_rollback
                failed=1
                continue
            fi
            if ! _nix_publish_file "$hardware_output" "$hardware_module"; then
                printf 'Could not write the Nix hardware module.\n' >&2
                rm -f -- "$hardware_output"
                _nix_git_rollback
                failed=1
                continue
            fi
        fi

        if [ "${flake_count:-0}" -gt 0 ]; then
            flake_module=$(_nix_flakes_module_path "$scope")
            flake_output=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-flakes.XXXXXX") || {
                _nix_git_rollback
                failed=1
                continue
            }
            if ! _nix_flake_cli import-bundle "$scope" "$bundle" "$flake_output"; then
                printf 'Could not merge the manifest Nix flakes for %s.\n' "$scope" >&2
                rm -f -- "$flake_output"
                _nix_git_rollback
                failed=1
                continue
            fi
            if ! _nix_publish_file "$flake_output" "$flake_module"; then
                printf 'Could not write the Nix flakes module for %s.\n' "$scope" >&2
                rm -f -- "$flake_output"
                _nix_git_rollback
                failed=1
                continue
            fi
            flake_applied=1
        fi

        if ! _nix_write_module "$scope" "${merged[@]}"; then
            printf 'Could not write the LinuxToys Nix module for %s.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        fi
        if ! _nix_ensure_import "$scope"; then
            printf 'Could not import the LinuxToys Nix module for %s.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        fi
        if ! _nix_rebuild "$scope"; then
            printf 'The %s Nix rebuild failed. Manifest packages were not applied.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        fi
        _nix_git_clear
    done

    ((failed == 0)) || return 1
    _nix_sync_registry || printf 'Warning: could not update the Nix Action Registry entries.\n' >&2
    if [ "$flake_applied" -eq 1 ]; then
        _nix_sync_flake_registry \
            || printf 'Warning: could not update the Nix flake Action Registry entries.\n' >&2
    fi
    printf 'Nix manifest applied.\n'
    return 0
}

_nix_scope_selects_package() {
    local scope="$1" attr="$2" item
    while IFS= read -r item; do
        [ "$item" = "$attr" ] && return 0
    done < <(_nix_module_read_packages "$scope")
    while IFS= read -r item; do
        [ "$item" = "$attr" ] && return 0
    done < <(_nix_extension_hosts "$scope")
    while IFS= read -r item; do
        [ "$item" = "$attr" ] && return 0
    done < <(_nix_service_names "$scope")
    return 1
}

# A rebuild can succeed while the queued package never reached any module
# (for example a damaged module that could not be parsed). Verify the write
# before retiring the operation; otherwise the queue would be cleared and the
# user would be left with the "no pending operations" result and no package.
_nix_verify_applied_packages() {
    local scope="$1" queue="$2" attr action failed=0
    while IFS=$'\t' read -r attr action; do
        [ -n "$attr" ] && [ "$action" = "install" ] || continue
        if ! _nix_scope_selects_package "$scope" "$attr"; then
            printf 'The queued Nix package %s was not written to the %s module.\n' \
                "$attr" "$scope" >&2
            failed=1
        fi
    done < <(jq -r --arg scope "$scope" \
        '.operations[] | select((.kind // "package") == "package" and .scope == $scope) | [.attr, .action] | @tsv' \
        "$queue" 2>/dev/null)
    return "$failed"
}

nix_apply_operations() {
    local queue lock scopes scope attr action host extension
    local extension_module extension_render service_module service_render
    local hardware_module hardware_render
    local flake_id flake_scope flake_source flake_target flake_output flake_scope_list
    local -a current merged applied_ids flake_ids
    local -A wanted flake_sources
    local failed=0 ids_json temporary repaired bad_kind bad_scope
    queue=$(_nix_queue_file)
    [ -s "$queue" ] || {
        printf 'No pending Nix operations (queue: %s).\n' "$queue"
        return 0
    }
    _nix_ensure_daemon_access || return $?
    _nix_ensure_host_tools jq git || {
        printf 'jq and git are required to apply the Nix queue.\n' >&2
        return 1
    }
    # An unreadable queue is not an empty queue. Repair it first so a damaged
    # file cannot silently clear the user's pending installs.
    if ! jq -e 'type == "object" and (.operations | type == "array") and all(.operations[]; type == "object")' \
        "$queue" >/dev/null 2>&1; then
        printf 'Repairing the Nix queue...\n'
        repaired=$(_nix_queue_repair) || repaired=""
        if [ -z "$repaired" ] || [ "$repaired" = "0" ]; then
            printf 'The Nix queue is unreadable and no pending operation could be recovered; the damaged file was kept as a backup.\n' >&2
            return 1
        fi
        printf 'Recovered %s pending Nix operation(s).\n' "$repaired"
        queue=$(_nix_queue_file)
    fi
    if [ "$(_nix_queue_repair_needed)" = "1" ]; then
        printf 'Repairing malformed Nix queue entries...\n'
        repaired=$(_nix_queue_repair) || repaired=""
        if [ -z "$repaired" ] || [ "$repaired" = "0" ]; then
            printf 'The Nix queue entries are invalid and could not be repaired; the damaged file was kept as a backup.\n' >&2
            return 1
        fi
        printf 'Recovered %s pending Nix operation(s).\n' "$repaired"
        queue=$(_nix_queue_file)
    fi
    mkdir -p -- "$(dirname -- "$queue")" 2>/dev/null || true
    lock="${queue}.lock"
    exec 9>"$lock" || return 1
    if command -v flock >/dev/null 2>&1; then
        flock -w 10 9 || {
            printf 'Another Nix operation is already running.\n' >&2
            return 1
        }
        # A daemon-access re-exec would inherit this locked descriptor and the
        # restarted apply pass would wait on itself. Gate re-execution instead.
        _NIX_QUEUE_LOCK_HELD=1
    fi

    scopes=$(jq -r '.operations[] | .scope, (.scopes[]?)' "$queue" 2>/dev/null | sed '/^$/d' | sort -u)
    if [ -z "$scopes" ]; then
        if jq -e '(.operations | length) > 0' "$queue" >/dev/null 2>&1; then
            printf 'The Nix queue contains operations but none has a valid scope.\n' >&2
            return 1
        fi
        printf 'No pending Nix operations (queue: %s).\n' "$queue"
        return 0
    fi
    bad_kind=$(jq -r \
        '.operations[] | (.kind // "package") | select(. != "package" and . != "extension" and . != "service" and . != "hardware" and . != "flake")' \
        "$queue" 2>/dev/null | head -n1)
    bad_scope=$(jq -r \
        '.operations[] | ((.scope // "") | select(. != "home-manager" and . != "system")), ((.scopes // [])[] | select(. != "home-manager" and . != "system"))' \
        "$queue" 2>/dev/null | head -n1)
    if [ -n "$bad_kind" ] || [ -n "$bad_scope" ]; then
        printf 'Repairing malformed Nix queue entries...\n'
        repaired=$(_nix_queue_repair) || repaired=""
        if [ -z "$repaired" ] || [ "$repaired" = "0" ]; then
            printf 'The Nix queue entries are invalid and could not be repaired; the damaged file was kept as a backup.\n' >&2
            return 1
        fi
        printf 'Recovered %s pending Nix operation(s).\n' "$repaired"
        queue=$(_nix_queue_file)
        scopes=$(jq -r '.operations[] | .scope, (.scopes[]?)' "$queue" 2>/dev/null | sed '/^$/d' | sort -u)
    fi

    # Retire imported-flake state records and stage their remaining generated
    # modules before the normal per-scope module write/rebuild. This keeps flake
    # removals on the same declarative queue path as packages and lets a single
    # rebuild apply both when they share a scope.
    while IFS= read -r flake_id; do
        [ -n "$flake_id" ] && flake_ids+=("$flake_id")
    done < <(jq -r '.operations[] | select((.kind // "package") == "flake") | .ids[]?' \
        "$queue" 2>/dev/null)
    if ((${#flake_ids[@]})); then
        flake_output=$(_nix_flake_cli remove "${flake_ids[@]}") || {
            printf 'Could not remove the imported Nix flake.\n' >&2
            return 1
        }
        if [ -z "$flake_output" ]; then
            printf 'Could not determine which Nix module to rebuild for the removed flake.\n' >&2
            return 1
        fi
        while IFS=$'\t' read -r flake_scope flake_source; do
            [ -n "$flake_scope" ] && [ -n "$flake_source" ] || continue
            case "$flake_scope" in
                system|home-manager)
                    flake_sources["$flake_scope"]="$flake_source"
                    ;;
                *)
                    printf 'Invalid flake install scope: %s\n' "$flake_scope" >&2
                    rm -f -- "$flake_source" 2>/dev/null || true
                    return 1
                    ;;
            esac
        done <<<"$flake_output"
        flake_scope_list=""
        if ((${#flake_sources[@]})); then
            flake_scope_list=$(printf '%s\n' "${!flake_sources[@]}")
        fi
        scopes=$(printf '%s\n%s\n' "$scopes" "$flake_scope_list" \
            | sed '/^$/d' | sort -u)
    fi

    for scope in $scopes; do
        _nix_git_begin "apply Nix package operations ($scope)"
        mapfile -t current < <(_nix_module_read_packages "$scope")
        wanted=()
        for attr in "${current[@]}"; do
            [ -n "$attr" ] && wanted["$attr"]=1
        done
        while IFS=$'\t' read -r attr action; do
            [ -n "$attr" ] && [ -n "$action" ] || continue
            if ! _nix_valid_attr "$attr"; then
                printf 'Refusing invalid Nix package name: %s\n' "$attr" >&2
                failed=1
                continue
            fi
            if [ "$action" = "install" ]; then
                wanted["$attr"]=1
            else
                unset 'wanted[$attr]'
            fi
        done < <(jq -r --arg scope "$scope" \
            '.operations[] | select((.kind // "package") == "package" and .scope == $scope) | [.attr, .action] | @tsv' "$queue")

        # Removing an extension leaves its host installed: the app remains in
        # the plain package list even after the extension module drops it.
        while IFS=$'\t' read -r host action; do
            [ -n "$host" ] || continue
            if [ "$action" = "remove" ]; then
                wanted["$host"]=1
            fi
        done < <(jq -r --arg scope "$scope" \
            '.operations[] | select((.kind // "package") == "extension" and .scope == $scope) | [.host, .action] | @tsv' "$queue")

        merged=()
        ((${#wanted[@]})) && mapfile -t merged < <(printf '%s\n' "${!wanted[@]}" | sort)

        # Publish the staged imported-flake module before the main module write,
        # so the single rebuild below sees the remaining flakes.
        if [ -n "${flake_sources[$scope]:-}" ]; then
            flake_target=$(_nix_flakes_module_path "$scope")
            if ! _nix_publish_file "${flake_sources[$scope]}" "$flake_target"; then
                printf 'Could not write the imported Nix flake module for %s.\n' "$scope" >&2
                _nix_git_rollback
                failed=1
                continue
            fi
            unset 'flake_sources[$scope]'
        fi

        # Extension selection is applied before the main module is written so
        # the wrapped hosts can be kept out of the plain package list.
        extension_module=$(_nix_extensions_module_path "$scope")
        extension_render=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-extensions.XXXXXX") || {
            printf 'Could not prepare the Nix extensions module for %s.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        }
        if ! _nix_extensions_cli apply "$scope" "$extension_module" "$queue" "$extension_render"; then
            printf 'Could not apply queued Nix extensions for %s.\n' "$scope" >&2
            rm -f -- "$extension_render"
            _nix_git_rollback
            failed=1
            continue
        fi
        if ! _nix_publish_file "$extension_render" "$extension_module"; then
            printf 'Could not write the Nix extensions module for %s.\n' "$scope" >&2
            rm -f -- "$extension_render"
            _nix_git_rollback
            failed=1
            continue
        fi

        # Service selection is applied before the main module as well; its
        # attributes are filtered out of the plain package list.
        service_module=$(_nix_services_module_path "$scope")
        service_render=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-services.XXXXXX") || {
            printf 'Could not prepare the Nix services module for %s.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        }
        if ! _nix_services_cli apply "$scope" "$service_module" "$queue" "$service_render"; then
            printf 'Could not apply queued Nix services for %s.\n' "$scope" >&2
            rm -f -- "$service_render"
            _nix_git_rollback
            failed=1
            continue
        fi
        if ! _nix_publish_file "$service_render" "$service_module"; then
            printf 'Could not write the Nix services module for %s.\n' "$scope" >&2
            rm -f -- "$service_render"
            _nix_git_rollback
            failed=1
            continue
        fi

        if [ "$scope" = "system" ]; then
            hardware_module=$(_nix_hardware_module_path)
            hardware_render=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-hardware.XXXXXX") || {
                printf 'Could not prepare the Nix hardware module.\n' >&2
                _nix_git_rollback
                failed=1
                continue
            }
            if ! _nix_hardware_cli apply \
                "$hardware_module" "$queue" "$hardware_render"; then
                printf 'Could not apply queued Nix hardware operations.\n' >&2
                rm -f -- "$hardware_render"
                _nix_git_rollback
                failed=1
                continue
            fi
            if ! _nix_publish_file "$hardware_render" "$hardware_module"; then
                printf 'Could not write the Nix hardware module.\n' >&2
                rm -f -- "$hardware_render"
                _nix_git_rollback
                failed=1
                continue
            fi
        fi

        # Every queued scope is rebuilt even when the module list did not change:
        # a previous failed rebuild leaves the module updated and the operation
        # queued, so retrying must not assume the profile is current.
        if ! _nix_write_module "$scope" "${merged[@]}"; then
            printf 'Could not write the LinuxToys Nix module for %s.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        fi
        if ! _nix_ensure_import "$scope"; then
            printf 'Could not import the LinuxToys Nix module for %s.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        fi
        if ! _nix_verify_applied_packages "$scope" "$queue"; then
            printf 'The %s Nix module did not keep every queued package; pending operations were kept.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        fi
        if ! _nix_rebuild "$scope"; then
            printf 'The %s Nix rebuild failed. Pending operations were kept.\n' "$scope" >&2
            _nix_git_rollback
            failed=1
            continue
        fi
        _nix_git_clear
        while IFS= read -r extension; do
            [ -n "$extension" ] && applied_ids+=("$extension")
        done < <(jq -r --arg scope "$scope" \
            '.operations[] | select(.scope == $scope or ((.scopes // []) | index($scope))) | .id' "$queue")
    done

    if [ "$failed" -ne 0 ]; then
        printf 'Nix package operations did not fully complete.\n' >&2
        return 1
    fi

    if ((${#flake_ids[@]})); then
        _nix_sync_flake_registry --removed "${flake_ids[@]}" \
            || printf 'Warning: could not update the Nix flake Action Registry entries.\n' >&2
        _nix_cleanup_flake_wrappers \
            || printf 'Warning: could not clean up unused Nix flake wrappers.\n' >&2
    fi

    _nix_sync_registry || printf 'Warning: could not update the Nix Action Registry entries.\n' >&2

    if ((${#applied_ids[@]})); then
        ids_json=$(printf '%s\n' "${applied_ids[@]}" | jq -R . | jq -s .)
        temporary=$(mktemp "${queue}.XXXXXX") || return 1
        if jq --argjson ids "$ids_json" \
            '.operations = [.operations[] | select(.id as $id | ($ids | index($id)) | not)]' \
            "$queue" >"$temporary"; then
            mv -f -- "$temporary" "$queue"
        else
            rm -f -- "$temporary"
            return 1
        fi
    fi
    printf 'Nix package operations applied successfully.\n'
    return 0
}

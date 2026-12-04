#!/usr/bin/env bash
# name: Homebrew
# description: brew_desc
# icon: brew.png
# repo: https://brew.sh/
# architectures: x86_64, aarch64
# requires-script-api: 1

if ! brew_bin=$(_brew_executable); then
    brew_installer=$(mktemp) || exit 1
    trap 'rm -f "$brew_installer"' EXIT
    curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh -o "$brew_installer" \
        || die "Failed to download the Homebrew installer"
    # Homebrew's non-interactive installer probes sudo with `sudo -n -v` and
    # `sudo -n -l`. run0-sudo (systemd) authenticates every command through
    # polkit, and a LinuxToys polkit session is also a root broker rather than
    # a sudoers ticket, so those probes fail there. Install into the user's own
    # prefix and skip sudo entirely: the default /home/linuxbrew prefix is
    # root-owned and would need it.
    brew_sudo=$(_sudo_command_path 2>/dev/null) || brew_sudo=""
    brew_prefix=""
    brew_use_user_prefix=0
    if [ -z "$brew_sudo" ] || _sudo_uses_run0_sudo "$brew_sudo"; then
        brew_use_user_prefix=1
    elif declare -F _lt_priv_status >/dev/null 2>&1 && _lt_priv_status; then
        # The polkit broker is not a sudoers ticket, so the installer's
        # `sudo -n` probes cannot use it; use the writable user prefix.
        brew_use_user_prefix=1
    elif "$brew_sudo" -n true 2>/dev/null; then
        # A cached sudo ticket works with the installer's own sudo probes.
        brew_use_user_prefix=0
    else
        # Polkit first: a successful (or declined) session still leaves the
        # home-directory prefix available without another password prompt.
        if _lt_priv_ensure >/dev/null 2>&1; then
            brew_use_user_prefix=1
        else
            case $? in
                4) brew_use_user_prefix=1 ;;
                *) brew_use_user_prefix=0 ;;
            esac
        fi
    fi
    if (( brew_use_user_prefix )); then
        # Ignore an inherited HOMEBREW_PREFIX that points at the unwritable
        # system prefix (a shellenv from a previous attempt can export it even
        # when the installation itself is gone).
        brew_prefix="$HOME/.linuxbrew"
        if [ -n "${HOMEBREW_PREFIX:-}" ] && [[ "$HOMEBREW_PREFIX" = /* ]] \
            && { [ -w "$HOMEBREW_PREFIX" ] \
                || [ -w "$(dirname -- "$HOMEBREW_PREFIX")" ]; }; then
            brew_prefix="$HOMEBREW_PREFIX"
        fi
        mkdir -p -- "$brew_prefix" || die "Failed to create Homebrew prefix $brew_prefix"
        env NONINTERACTIVE=1 HOMEBREW_NO_SUDO=1 HOMEBREW_PREFIX="$brew_prefix" \
            /bin/bash "$brew_installer" || die "Failed to install Homebrew"
    else
        askpass command env NONINTERACTIVE=1 /bin/bash "$brew_installer" \
            || die "Failed to install Homebrew"
    fi
    brew_bin=$(_brew_executable) || die "Homebrew is unavailable after installation"
    brew_prefix=$("$brew_bin" --prefix) || die "Unable to determine Homebrew prefix"
    brew_prefix64=$(printf '%s' "$brew_prefix" | base64 | tr -d '\n')
    _append_transmap "homebrew-manager $brew_prefix64"
    if [ -f "$HOME/.bashrc" ]; then
        prep_edit "$HOME/.bashrc"
        eval "$("$brew_bin" shellenv)"
        printf 'eval "$(%q shellenv)"\n' "$brew_bin" >> "$HOME/.bashrc"
    fi
    if [ -f "$HOME/.zshrc" ]; then
        prep_edit "$HOME/.zshrc"
        printf 'eval "$(%q shellenv)"\n' "$brew_bin" >> "$HOME/.zshrc"
    fi
    if [ -f "$HOME/.config/fish/config.fish" ]; then
        prep_edit "$HOME/.config/fish/config.fish"
        printf '%s shellenv | source\n' "$brew_bin" >> "$HOME/.config/fish/config.fish"
    fi
fi
_brew_ensure_pkgconfig "$brew_bin" \
    || die "Failed to configure pkg-config for Homebrew"
_brew_source_changed
info "$finishmsg"

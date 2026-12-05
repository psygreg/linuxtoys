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
    # Homebrew's installer probes /usr/bin/sudo directly for its prefix setup,
    # so a polkit broker cannot satisfy those probes. Prefer polkit anyway:
    # create the standard prefix through the broker, hand it to the invoking
    # user, and run the installer unprivileged. If polkit is unavailable or
    # declined, fall back to a writable prefix owned by the user, which needs
    # no elevation at all.
    brew_system_prefix=/home/linuxbrew/.linuxbrew
    brew_prefix=""
    brew_inherited_prefix=""
    if [[ -n "${HOMEBREW_PREFIX:-}" ]]; then
        brew_inherited_prefix="${HOMEBREW_PREFIX%/}"
    fi
    if [[ -n "$brew_inherited_prefix" ]] \
        && (( ${#brew_inherited_prefix} <= ${#brew_system_prefix} )) \
        && _brew_prefix_writable "$brew_inherited_prefix"; then
        brew_prefix="$brew_inherited_prefix"
    elif _brew_prefix_writable "$brew_system_prefix"; then
        brew_prefix="$brew_system_prefix"
    elif _lt_priv_ensure >/dev/null 2>&1; then
        brew_user=$(id -un 2>/dev/null) || brew_user=""
        brew_group=$(id -gn 2>/dev/null) || brew_group=""
        if [[ -n "$brew_user" && -n "$brew_group" ]] \
            && _lt_priv_run install -d -o "$brew_user" -g "$brew_group" \
                -m 0755 "$brew_system_prefix" >/dev/null 2>&1 \
            && _brew_prefix_writable "$brew_system_prefix"; then
            brew_prefix="$brew_system_prefix"
        fi
    fi
    if [[ -z "$brew_prefix" ]]; then
        brew_prefix=$(_brew_user_prefix) \
            || die "Home directory is too long for a user Homebrew prefix; enable polkit to install to $brew_system_prefix"
        mkdir -p -- "$brew_prefix" || die "Failed to create Homebrew prefix $brew_prefix"
    fi
    # The installer's --path option is authoritative; HOMEBREW_PREFIX from an
    # old shellenv is deliberately not inherited. HOMEBREW_NO_SUDO keeps the
    # installer from probing /usr/bin/sudo after the prefix is prepared.
    env -u HOMEBREW_PREFIX NONINTERACTIVE=1 HOMEBREW_NO_SUDO=1 \
        /bin/bash "$brew_installer" --path "$brew_prefix" \
        || die "Failed to install Homebrew"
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

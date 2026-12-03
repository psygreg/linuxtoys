#!/bin/bash
# name: Oh My Zsh
# version: 1.0
# description: omz_desc
# icon: zsh.png
# compat: arch, debian, fedora, ubuntu, !cachy, suse, ostree, rhel
# repo: https://ohmyz.sh
# compat: !steamos

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_
sudo_rq
pkg_install zsh

# Upstream resolves the installation directory from ZDOTDIR/ZSH; mirror that
# choice so a repair targets the same folder the installer uses.
OMZ_ZDOT="${ZDOTDIR:-$HOME}"
if [ -n "${ZDOTDIR:-}" ] && [ "$ZDOTDIR" != "$HOME" ]; then
    OMZ_DIR="${ZSH:-$ZDOTDIR/ohmyzsh}"
else
    OMZ_DIR="${ZSH:-$HOME/.oh-my-zsh}"
fi
OMZ_DIR="${OMZ_DIR%/}"
if [ -z "$OMZ_DIR" ] || [ "$OMZ_DIR" = "/" ] || [ "$OMZ_DIR" = "$HOME" ]; then
    die "Invalid Oh My Zsh installation directory: ${OMZ_DIR:-<empty>}"
fi
OMZ_ZSHRC="$OMZ_ZDOT/.zshrc"

# Ensure the zsh config loads the installation, preserving an existing config
# that already has its own settings.
configure_omz_zshrc() {
    local zshrc="$OMZ_ZSHRC" line

    grep -Eq '^[[:space:]]*[^#[:space:]].*oh-my-zsh\.sh' "$zshrc" 2>/dev/null && return 0

    if [ -f "$zshrc" ]; then
        prep_edit "$zshrc"
    else
        prep_create "$zshrc"
    fi

    if [ ! -s "$zshrc" ] && [ -f "$OMZ_DIR/templates/zshrc.zsh-template" ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            case "$line" in
                'export ZSH='*)
                    printf 'export ZSH=%q\n' "$OMZ_DIR"
                    ;;
                *)
                    printf '%s\n' "$line"
                    ;;
            esac
        done < "$OMZ_DIR/templates/zshrc.zsh-template" > "$zshrc" \
            || die "Failed to write $zshrc"
    else
        {
            printf '\n# Oh My Zsh\n'
            printf 'export ZSH=%q\n' "$OMZ_DIR"
            printf 'ZSH_THEME="robbyrussell"\n'
            printf 'plugins=(git)\n'
            printf 'source "$ZSH/oh-my-zsh.sh"\n'
        } >> "$zshrc" || die "Failed to update $zshrc"
    fi
}

set_omz_shell() {
    local zsh_bin
    zsh_bin=$(type -p zsh) || zsh_bin=""
    [ -n "$zsh_bin" ] || die "Unable to locate the zsh binary"
    shell_change "$zsh_bin"
}

if [ -e "$OMZ_DIR" ] || [ -L "$OMZ_DIR" ]; then
    if [ -d "$OMZ_DIR" ] && [ -f "$OMZ_DIR/oh-my-zsh.sh" ]; then
        # A previous attempt left a working installation behind: update it in
        # place and repair the shell config instead of re-cloning over custom
        # themes and plugins.
        if [ -f "$OMZ_DIR/tools/upgrade.sh" ] && [ -e "$OMZ_DIR/.git" ]; then
            ZSH="$OMZ_DIR" zsh "$OMZ_DIR/tools/upgrade.sh" \
                || warn "Could not update Oh My Zsh; keeping the existing installation."
        fi
        configure_omz_zshrc
        set_omz_shell
        info "$finishmsg"
        exit 0
    fi

    # An incomplete installation cannot be repaired in place. Keep it for the
    # user and let the upstream installer start from a clean directory.
    OMZ_BACKUP="${OMZ_DIR}.broken-$(date +%Y%m%d-%H%M%S)"
    [ ! -e "$OMZ_BACKUP" ] || OMZ_BACKUP="${OMZ_BACKUP}-$$"
    mv "$OMZ_DIR" "$OMZ_BACKUP" \
        || die "Unable to move the incomplete Oh My Zsh directory out of the way"
    warn "An incomplete Oh My Zsh installation was moved to $OMZ_BACKUP."
fi

if [ -f "$OMZ_ZSHRC" ]; then
    prep_edit "$OMZ_ZSHRC"
else
    prep_create "$OMZ_ZSHRC"
fi
prep_tmp_noram
if (
    sh -c "$(curl -fsSL https://install.ohmyz.sh/) --unattended" \
        && [ -f "$OMZ_DIR/oh-my-zsh.sh" ]
); then
    configure_omz_zshrc
    set_omz_shell
    info "$finishmsg"
else
    die "Unable to complete installation"
fi

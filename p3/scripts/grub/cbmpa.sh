#!/bin/bash
# name: CBMPA GRUB Theme
# version: 1.0
# description: cbmpa_grub_desc
# icon: grubtrfs.svg
# compat: ubuntu, debian, arch, fedora, suse, !cachy, !ostree
# nocontainer
# repo: https://github.com/Miranda3000-CPU/cbmpa

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
source "$SCRIPT_DIR/libs/boot.bash"
_lang_

GRUB_DEFAULT="/etc/default/grub"
GRUB_BACKUP="/etc/default/grub.linuxtoys.bak"
THEME_NAME="CBMPA"
REPO_URL="https://github.com/Miranda3000-CPU/cbmpa.git"

# Detect GRUB directory (/boot/grub2 on Fedora/RHEL/SUSE, /boot/grub elsewhere)
detect_grub_dir() {
    if [ -d /boot/grub2 ]; then
        echo "/boot/grub2"
    elif [ -d /boot/grub ]; then
        echo "/boot/grub"
    else
        return 1
    fi
}

# Set or update a key=value option in /etc/default/grub
set_grub_option() {
    local key="$1"
    local value="$2"
    if sudo_ grep -qE "^#?${key}=" "$GRUB_DEFAULT"; then
        sudo_ sed -i "s|^#\?${key}=.*|${key}=${value}|" "$GRUB_DEFAULT"
    else
        echo "${key}=${value}" | sudo_ tee -a "$GRUB_DEFAULT" >/dev/null
    fi
}

install_theme() {
    local grub_dir="$1"
    local target_dir="${grub_dir}/themes/${THEME_NAME}"
    local tmp_dir

    pkg_install git

    tmp_dir="$(mktemp -d)"
    trap 'rm -rf "$tmp_dir"' RETURN

    git clone --depth 1 "$REPO_URL" "$tmp_dir" || fatal "Failed to clone $REPO_URL"

    if [ ! -d "${tmp_dir}/themes/${THEME_NAME}" ]; then
        fatal "Theme directory not found in repository."
    fi

    sudo_ mkdir -p "$target_dir"
    sudo_ cp -a "${tmp_dir}/themes/${THEME_NAME}/." "$target_dir/"
    sudo_ chown -R root:root "$target_dir"
    sudo_ chmod -R 755 "$target_dir"

    # Preserve the original /etc/default/grub once
    if [ ! -f "$GRUB_BACKUP" ]; then
        sudo_ cp "$GRUB_DEFAULT" "$GRUB_BACKUP"
    fi

    set_grub_option "GRUB_THEME" "\"${target_dir}/theme.txt\""
    set_grub_option "GRUB_TIMEOUT_STYLE" "menu"
    set_grub_option "GRUB_TIMEOUT" "5"

    # Comment out GRUB_BACKGROUND to avoid conflicts
    if sudo_ grep -q '^GRUB_BACKGROUND=' "$GRUB_DEFAULT"; then
        sudo_ sed -i "s|^GRUB_BACKGROUND=|#GRUB_BACKGROUND=|g" "$GRUB_DEFAULT"
    fi

    bootloader_upd
    zeninf "CBMPA GRUB theme installed! Reboot to see the changes."
}

restore_original() {
    local grub_dir="$1"
    local target_dir="${grub_dir}/themes/${THEME_NAME}"

    if [ -f "$GRUB_BACKUP" ]; then
        sudo_ cp "$GRUB_BACKUP" "$GRUB_DEFAULT"
        sudo_ rm -f "$GRUB_BACKUP"
    else
        sudo_ sed -i "\|^GRUB_THEME=.*${THEME_NAME}|d" "$GRUB_DEFAULT"
    fi

    if [ -d "$target_dir" ]; then
        sudo_ rm -rf "$target_dir"
    fi

    bootloader_upd
    zeninf "Original GRUB configuration restored! Reboot to see the changes."
}

# Verify GRUB is present
if [ ! -f "$GRUB_DEFAULT" ]; then
    fatal "GRUB configuration ($GRUB_DEFAULT) not found."
fi

GRUB_DIR="$(detect_grub_dir)" || fatal "No GRUB directory (/boot/grub or /boot/grub2) found."

# Ask user whether to install or restore
ACTION=$(zenity --list --radiolist \
    --title="CBMPA GRUB Theme" \
    --text="Choose an action:" \
    --column="Select" --column="Action" --column="Description" \
    TRUE "install" "Install CBMPA GRUB theme" \
    FALSE "restore" "Restore original GRUB (uninstall theme)" \
    --width=480 --height=240 2>/dev/null) || exit 0

sudo_rq

case "$ACTION" in
    install)
        install_theme "$GRUB_DIR"
        ;;
    restore)
        restore_original "$GRUB_DIR"
        ;;
esac

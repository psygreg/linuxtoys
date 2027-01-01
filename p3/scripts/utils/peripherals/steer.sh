#!/bin/bash
# name: Oversteer
# version: 1.0
# description: oversteer_desc
# icon: oversteer.png
# repo: https://github.com/berarma/oversteer
# compat: !steamos

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_
sudo_rq
pkg_flat io.github.berarma.Oversteer
if is_solus; then
    UDEV_RULES_DIR="/usr/lib/udev/rules.d/"
    prep_create "$UDEV_RULES_DIR/99-fanatec-wheel-perms.rules" "$UDEV_RULES_DIR/99-logitech-wheel-perms.rules" "$UDEV_RULES_DIR/99-thrustmaster-wheel-perms.rules"
else
    UDEV_RULES_DIR="/etc/udev/rules.d/"
    prep_create "$UDEV_RULES_DIR/99-fanatec-wheel-perms.rules" "$UDEV_RULES_DIR/99-logitech-wheel-perms.rules" "$UDEV_RULES_DIR/99-thrustmaster-wheel-perms.rules"
fi
prep_tmp
for rules in 99-fanatec-wheel-perms.rules 99-logitech-wheel-perms.rules 99-thrustmaster-wheel-perms.rules; do
    download_file "https://github.com/berarma/oversteer/raw/refs/heads/master/data/udev/$rules" "$rules" \
        || fatal "Failed to download $rules"
    sudo install -o root -g root -m 644 "$rules" "$UDEV_RULES_DIR/$rules" \
        || fatal "Failed to install $rules"
done
zeninf "$msg146"
xdg-open https://github.com/berarma/oversteer?tab=readme-ov-file#supported-devices
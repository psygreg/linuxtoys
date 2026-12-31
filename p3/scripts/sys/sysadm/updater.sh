#!/bin/bash
# name: autosysup
# description: autosysup_desc
# icon: linuxtoys.svg
# compat: ubuntu, debian, fedora, solus, rhel, manjaro
# systemd: yes
# nocontainer
# new

source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_
sudo_rq

prep_tmp

download_unit() {
    local unit="$1"
    local url="https://raw.githubusercontent.com/psygreg/linuxtoys/master/resources/sysup/$unit"
    rm -f "$unit"
    wget --tries=5 --waitretry=2 --timeout=30 --retry-connrefused -O "$unit" "$url" \
        || fatal "Failed to download $unit"
    [ -s "$unit" ] && grep -q '^\[Unit\]' "$unit" \
        || fatal "Downloaded $unit is empty or invalid"
}

download_unit linuxtoys-update.service
download_unit linuxtoys-update.timer
download_unit linuxtoys-flatpak-update.service
download_unit linuxtoys-flatpak-update.timer

prep_create /etc/systemd/system/linuxtoys-update.service
prep_create /etc/systemd/system/linuxtoys-update.timer
copy_ -f linuxtoys-update.service /etc/systemd/system/linuxtoys-update.service
copy_ -f linuxtoys-update.timer /etc/systemd/system/linuxtoys-update.timer
sudo systemctl daemon-reload

if command -v flatpak &>/dev/null; then
    prep_create ~/.config/systemd/user/linuxtoys-flatpak-update.service
    prep_create ~/.config/systemd/user/linuxtoys-flatpak-update.timer
    copy_ -f linuxtoys-flatpak-update.service ~/.config/systemd/user/linuxtoys-flatpak-update.service
    copy_ -f linuxtoys-flatpak-update.timer ~/.config/systemd/user/linuxtoys-flatpak-update.timer
fi

systemctl --user daemon-reload

sysd_enable linuxtoys-update.timer
sysd_start linuxtoys-update.timer

if command -v flatpak &>/dev/null; then
    sysd_enable_usr linuxtoys-flatpak-update.timer
    sysd_start_usr linuxtoys-flatpak-update.timer
fi

zeninf "$msg018"

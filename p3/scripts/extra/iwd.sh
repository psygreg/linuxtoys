#!/bin/bash
# name: iNet Wireless Daemon
# version: 1.0
# description: iwd_desc
# icon: iwd.svg
# reboot: yes
# noconfirm: yes
# compat: !cachy, !rhel, !zorin, !steamos
# nocontainer
# systemd: yes

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
# Dialog strings live in libs/lang/<code>.lib. The inline English floor keeps
# the script legible when a synced language file predates this key.
: "${_iwd_no_wifi_device:=No WiFi device found.}"
# detect wifi adapter (optional sysfs root argument exists for isolated tests)
has_wifi_device () {
    local root="${1:-/sys}"
    local iface phy dev type class

    # Wireless network interfaces (cfg80211 or WEXT)
    for iface in "$root"/class/net/*; do
        if [ -d "$iface/wireless" ] || [ -e "$iface/phy80211" ]; then
            return 0
        fi
    done
    # Registered wiphy devices
    for phy in "$root"/class/ieee80211/*; do
        if [ -e "$phy" ]; then
            return 0
        fi
    done
    # rfkill wlan entries (adapter present even if no netdev exists yet)
    for dev in "$root"/class/rfkill/*; do
        [ -r "$dev/type" ] || continue
        if read -r type < "$dev/type" && [ "$type" = "wlan" ]; then
            return 0
        fi
    done
    # PCI network controllers (class 0x028000: WiFi controller whose driver/netdev is not loaded)
    for dev in "$root"/bus/pci/devices/*; do
        [ -r "$dev/class" ] || continue
        if read -r class < "$dev/class" && [ "${class,,}" = "0x028000" ]; then
            return 0
        fi
    done
    return 1
}
# enable iwd
iwd_in () {
    # detect wifi adapter
    if has_wifi_device; then
        prep_tmp
        sudo_rq
        # install iwd
        if is_ublue; then
            # use their iwd installation script for ublue distros
            ujust iwd
            return 0
        elif is_ostree; then
            pkg_install --ostreecheck iwd
            # enforce iwd backend for networkmanager
            prep_create /etc/NetworkManager/conf.d/iwd.conf
            download_file https://raw.githubusercontent.com/psygreg/linuxtoys/refs/heads/master/resources/iwd.conf || fatal "Failed to download iwd.conf."
            sudo cp -f iwd.conf /etc/NetworkManager/conf.d/
            sysd_disable wpa_supplicant
            sysd_enable iwd
            return 0
        else
            pkg_install iwd
            if is_solus; then
                pkg_install network-manager-iwd
            fi
            # enforce iwd backend for networkmanager
            if is_solus; then
                sysd_disable wpa_supplicant
                sysd_stop wpa_supplicant
                sysd_enable iwd
                sysd_start iwd
            else
                prep_create /etc/NetworkManager/conf.d/iwd.conf
                download_file https://raw.githubusercontent.com/psygreg/linuxtoys/refs/heads/master/resources/iwd.conf || fatal "Failed to download iwd.conf."
                sudo cp -f iwd.conf /etc/NetworkManager/conf.d/
                # restart networkmanager with wpasupplicant disabled
                sysd_disable wpa_supplicant
                sysd_enable iwd
                sysd_stop wpa_supplicant
                sysd_start iwd
            fi
            return 0
        fi
    else
        nonfatal "$_iwd_no_wifi_device"
        exit 100
    fi
}
if iwd_in; then
    zeninf "$rebootmsg"
else
    fatal "iwd installation unsuccessful"
fi

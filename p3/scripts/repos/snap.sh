#!/bin/bash
# name: Snapcraft
# version: 1.0
# description: snap_desc
# icon: snap.png
# reboot: yes
# repo: https://snapcraft.io
# compat: !ostree, !steamos
# systemd: yes
# cachyos-mirrors-required: 0
# nocontainer
# architectures: x86_64, aarch64
# requires-script-api: 1

snap_packages=("snapd")
is_fedora && snap_packages+=("snapd-selinux")
askpass

# Some Ubuntu derivatives pin snapd out of APT instead of omitting it: Linux
# Mint ships /etc/apt/preferences.d/nosnap.pref with "Pin-Priority: -10", so
# the package preflight sees no candidate while snapd sits in the configured
# repositories. This script exists to install and enable Snap support, so lift
# the blocking preference before the preflight; prep_rm keeps a .bak and
# records the removal, so reverting the transaction restores the distro pin.
if is_debian || is_ubuntu; then
    apt_unblock_package snapd
fi

if is_suse; then
    if grep -qi tumbleweed /etc/os-release; then
        snap_repo="openSUSE_Tumbleweed"
    elif grep -qi slowroll /etc/os-release; then
        snap_repo="openSUSE_Slowroll"
    else
        snap_repo="openSUSE_Leap_$(. /etc/os-release; printf '%s' "$VERSION_ID")"
    fi

    if ! zypper lr -a 2>/dev/null | awk -F'|' '{gsub(/^[[:space:]]+|[[:space:]]+$/, "", $2); print $2}' | grep -Fxq snappy; then
        sudo_ zypper addrepo --refresh "https://download.opensuse.org/repositories/system:/snappy/$snap_repo" snappy || die "Failed to add the Snap repository"
    fi

    sudo_ zypper --gpg-auto-import-keys refresh || die "Failed to refresh the Snap repository"
    sudo_ zypper dup -y --from snappy || die "Failed to update packages from the Snap repository"
fi

pkg_install --ostreecheck "${snap_packages[@]}"

if is_suse; then
    { sysd_enable snapd && sysd_start snapd; } || die "Failed to enable snapd"
    { sysd_enable snapd.apparmor && sysd_start snapd.apparmor; } || die "Failed to enable snapd AppArmor support"
elif is_solus; then
    sudo_ ln -s /var/lib/snapd/snap /snap
fi

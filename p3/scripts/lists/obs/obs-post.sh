#!/usr/bin/env bash

obs_pipe () {
    local ver=$(curl -s "https://api.github.com/repos/dimtpap/obs-pipewire-audio-capture/releases/latest" | grep -oP '"tag_name": "\K(.*)(?=")')
    prep_tmp_noram
    mkdir obspipe
    cd obspipe
    download_file "https://github.com/dimtpap/obs-pipewire-audio-capture/releases/download/${ver}/linux-pipewire-audio-${ver}-flatpak-30.tar.gz" || { echo "Download failed"; cd ..; rm -rf obspipe; return 1; }
    _architecture_check files "linux-pipewire-audio-${ver}-flatpak-30.tar.gz"
    tar xvzf linux-pipewire-audio-${ver}-flatpak-30.tar.gz
    prep_dir "$HOME/.var/app/com.obsproject.Studio/config/obs-studio/plugins/linux-pipewire-audio"
    copy_ -rf linux-pipewire-audio/* $HOME/.var/app/com.obsproject.Studio/config/obs-studio/plugins/linux-pipewire-audio/
}

# intel QSV support
is_intel && { pkg_flat_extension com.obsproject.Studio org.freedesktop.Platform.VAAPI.Intel || fatal "Failed to install Intel VAAPI platform"; } || true

askpass
# check dependency for Pipewire Audio Capture plugin, xwayland and virtual camera
pkg_install wireplumber
if is_arch || is_cachy; then
    pkg_install xorg-xwayland v4l2loopback-dkms
elif is_solus; then
    if [[ "$(uname -r)" == *.current ]]; then
        pkg_install xorg-xwayland v4l2loopback-current
    else
        pkg_install xorg-xwayland v4l2loopback
    fi
elif is_debian || is_ubuntu; then
    pkg_exists xwayland v4l2loopback-dkms
    sudo_ env DEBIAN_FRONTEND=noninteractive apt-get install -y "${pkg_notfound[@]}"
    _append_transmap "pkg ${pkg_notfound[*]}"
    secureboot_check
elif is_fedora || is_rhel || { is_ostree && ! is_ublue; }; then
    summon_helpers
    rpmfusion_chk xorg-x11-server-Xwayland v4l2loopback
    secureboot_check
    pkg_install xorg-x11-server-Xwayland v4l2loopback
elif is_suse; then
    pkg_install xwayland v4l2loopback-autoload v4l2loopback-kmp-default v4l2loopback-utils
fi

obs_pipe

if flatpak info com.obsproject.Studio &>/dev/null; then
    flatpak override --user --nosocket=wayland com.obsproject.Studio
    _append_transmap "override user nosocket wayland com.obsproject.Studio"
fi

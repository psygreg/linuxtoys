#!/bin/bash
# name: Nvidia Drivers
# description: nv_desc
# icon: nvidia.svg
# nocontainer
# gpu: Nvidia
# compat: arch, fedora, rhel, debian, ubuntu, ostree, suse, solus, !cachy, !pika
# reboot: yes

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/helpers.lib"
_lang_

# Picks the driver branch from the installed GPU (see nvidia_driver_branch in
# sysinfo.bash): latest for Turing (GTX 16xx/RTX 20xx) and newer, 580 for
# Maxwell, Pascal and Volta, 470 for Kepler and Fermi.
_branch=$(nvidia_driver_branch)
if [ "$_branch" = "unsupported" ]; then
    die "${nv_gpu_unsupported:=No supported Nvidia GPU was found in your system.}"
    exit 100
fi

# The driver branch this GPU needs is not packaged for the current distro.
_unavailable () {
    die "${nv_driver_unavailable:=The Nvidia driver required by your GPU is not available for your distribution.}"
    exit 100
}

# True when APT has an install candidate for the package.
_apt_candidate () {
    local policy
    policy=$(LC_ALL=C apt-cache policy "$1" 2>/dev/null) || return 1
    grep -qE '^[[:space:]]*Candidate:[[:space:]]*[0-9]' <<< "$policy"
}

_install_arch () {
    manjaro_kernel_headers_install
    case "$_branch" in
        latest)
            pkg_install nvidia-open-dkms nvidia-utils nvidia-settings
            ;;
        580)
            pkg_remove nvidia-open nvidia-open-dkms nvidia-open-lts nvidia-settings nvidia-utils
            pkg_install nvidia-580xx-dkms nvidia-580xx-utils nvidia-580xx-settings
            ;;
        470)
            pkg_remove nvidia-open nvidia-open-dkms nvidia-open-lts nvidia-settings nvidia-utils
            pkg_install nvidia-470xx-dkms nvidia-470xx-utils nvidia-470xx-settings
            prep_tmp
            prep_create /etc/modprobe.d/10-nvidia.conf
            download_file https://raw.githubusercontent.com/psygreg/linuxtoys/master/resources/10-nvidia.conf || fatal "Failed to download NVIDIA modprobe configuration."
            copy_ 10-nvidia.conf /etc/modprobe.d/
            ;;
    esac
    initramfs_upd
    info "$rebootmsg"
}

_install_fedora () {
    local -a pkgs=()
    if [ "$_branch" = "latest" ] && is_rhel && [ "$(rpm -E %rhel)" = "10" ]; then
        pkg_install kernel-devel-matched kernel-headers
        sudo dnf config-manager --add-repo "https://developer.download.nvidia.com/compute/cuda/repos/rhel$(rpm -E %rhel)/$(arch)/cuda-rhel$(rpm -E %rhel).repo"
        sudo dnf clean expire-cache
        sudo dnf makecache
        pkg_install nvidia-open nvidia-container-toolkit
        secureboot_check
    else
        case "$_branch" in
            latest) pkgs=(akmod-nvidia xorg-x11-drv-nvidia-cuda) ;;
            580) pkgs=(akmod-nvidia-580xx xorg-x11-drv-nvidia-580xx-cuda) ;;
            470) pkgs=(akmod-nvidia-470xx xorg-x11-drv-nvidia-470xx-cuda) ;;
        esac
        rpmfusion_chk "${pkgs[@]}"
        secureboot_check
        pkg_install --allowerasing "${pkgs[@]}"
    fi
    initramfs_upd
    bootloader_upd
    zeninf "$msg036"
}

_install_ubuntu () {
    local drv_ver
    sudo apt update
    case "$_branch" in
        latest)
            drv_ver=$(apt-cache search '^nvidia-driver-[0-9]+-open$' |
                grep -oP 'nvidia-driver-\K[0-9]+(?=-open)' | sort -n | tail -1)
            [ -n "$drv_ver" ] || _unavailable
            pkg_install "nvidia-driver-$drv_ver-open"
            ;;
        580)
            _apt_candidate nvidia-driver-580 || _unavailable
            pkg_install nvidia-driver-580
            ;;
        470)
            _apt_candidate nvidia-driver-470 || _unavailable
            pkg_install nvidia-driver-470
            ;;
    esac
    secureboot_check
    zeninf "$msg036"
}

_install_debian () {
    local debian_ver
    if [ "$_branch" = "470" ]; then
        _unavailable
    fi
    prep_tmp
    pkg_install gcc lsb-release
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then
        prep_edit /etc/apt/sources.list.d/debian.sources
        sudo sed -i 's/^Components: \(.*\)main$/Components: \1main contrib non-free/' /etc/apt/sources.list.d/debian.sources
    else
        prep_edit /etc/apt/sources.list
        sudo sed -i 's/^deb http:\/\/\([^ ]*\) \([^ ]*\) main$/deb http:\/\/\1 \2 main contrib non-free/' /etc/apt/sources.list
        sudo sed -i 's/^deb-src http:\/\/\([^ ]*\) \([^ ]*\) main$/deb-src http:\/\/\1 \2 main contrib non-free/' /etc/apt/sources.list
    fi
    sudo apt update

    debian_ver=$(lsb_release -rs 2>/dev/null || true)
    debian_ver=${debian_ver%%.*}
    case "$debian_ver" in
        12|13)
            ;;
        *)
            # workaround for testing/sid users
            debian_ver="13"
            ;;
    esac

    download_file "https://developer.download.nvidia.com/compute/cuda/repos/debian$debian_ver/x86_64/cuda-keyring_1.1-1_all.deb" || fatal "Failed to download CUDA keyring package."
    pkg_fromfile "./cuda-keyring_1.1-1_all.deb"
    sudo apt update
    if [ "$_branch" = "latest" ]; then
        pkg_install nvidia-open cuda-toolkit
    else
        _apt_candidate nvidia-open-580 || _unavailable
        pkg_install nvidia-open-580
    fi
    initramfs_upd
    bootloader_upd
    secureboot_check
    zeninf "$msg036"
}

_install_ostree () {
    local -a pkgs=()
    case "$_branch" in
        latest) pkgs=(akmod-nvidia xorg-x11-drv-nvidia-cuda) ;;
        580) pkgs=(akmod-nvidia-580xx xorg-x11-drv-nvidia-580xx-cuda) ;;
        470) pkgs=(akmod-nvidia-470xx xorg-x11-drv-nvidia-470xx-cuda) ;;
    esac
    rpmfusion_chk "${pkgs[@]}"
    secureboot_check
    if [ "$_branch" = "latest" ]; then
        pkg_install "${pkgs[@]}"
    else
        rpm-ostree refresh-md
        pkg_remove akmod-nvidia xorg-x11-drv-nvidia-cuda
        pkg_install "${pkgs[@]}"
    fi
    prep_create /etc/modprobe.d/blacklist-nouveau-nova.conf
    sudo tee /etc/modprobe.d/blacklist-nouveau-nova.conf <<EOF
blacklist nouveau
blacklist nova_core
EOF
    kargs_upd "rd.driver.blacklist=nova_core" "modprobe.blacklist=nova_core" "rd.driver.blacklist=nouveau" "modprobe.blacklist=nouveau" "nvidia-drm.modeset=1"
    info "$rebootmsg"
}

_install_suse () {
    local repo_url
    case "$ID" in
        opensuse-tumbleweed|opensuse-slowroll) repo_url="https://download.nvidia.com/opensuse/tumbleweed" ;;
        opensuse-leap) repo_url='https://download.nvidia.com/opensuse/leap/$releasever' ;;
        *) die "Unsupported OpenSUSE variant: $ID" ;;
    esac
    if ! zypper lr | grep -q "^nvidia\s"; then
        sudo zypper ar -f "$repo_url" "nvidia"
    fi
    case "$_branch" in
        latest) pkg_install nvidia-open-driver-G07-signed-kmp-default nvidia-userspace-meta-G07 ;;
        580) pkg_install x11-video-nvidiaG06 nvidia-computeG06 ;;
        470) pkg_install x11-video-nvidiaG05 nvidia-computeG05 ;;
    esac
    initramfs_upd
    bootloader_upd
    zeninf "$msg036"
}

_install_solus () {
    case "$_branch" in
        latest)
            if eopkg info nvidia-open-current >/dev/null 2>&1; then
                pkg_install nvidia-open-current
            elif eopkg info nvidia-glx-driver-current >/dev/null 2>&1; then
                pkg_install nvidia-glx-driver-current
            else
                _unavailable
            fi
            ;;
        580)
            eopkg info nvidia-580-glx-driver-current >/dev/null 2>&1 || _unavailable
            pkg_install nvidia-580-glx-driver-current
            ;;
        470)
            eopkg info nvidia-470-glx-driver-current >/dev/null 2>&1 || _unavailable
            pkg_install nvidia-470-glx-driver-current
            ;;
    esac
    bootloader_upd
    info "$rebootmsg"
}

sudo_rq
if is_ostree; then
    _install_ostree
elif is_arch || is_cachy; then
    _install_arch
elif is_fedora || is_rhel; then
    _install_fedora
elif is_ubuntu; then
    _install_ubuntu
elif is_debian; then
    _install_debian
elif is_suse; then
    _install_suse
elif is_solus; then
    _install_solus
else
    die "$msg077"
fi

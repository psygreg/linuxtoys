#!/usr/bin/env bash
# name: eac2
# version: 1.0
# description: eac2_desc
# icon: eac.svg
# gregOS already ships the EAC2 kernel configuration, so only the Flatpak
# helper service is installed there. CachyOS uses its own signed EAC kernel
# and eac-setup procedure. SteamOS has its own signed-kernel/secure-boot
# procedure.
# compat: fedora, ostree, rhel, ubuntu, debian, cachy, suse, gregos, !steamos
# reboot: yes
# nocontainer

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_

# Dialog strings live in libs/lang/<code>.lib. The inline English floors keep
# the script readable when a synced language file predates these keys.
: "${_eac2_tainted:=The running kernel is tainted by an unsigned module. EAC2 cannot work in this state. Remove the external driver, or reboot without loading it, then run this script again.}"
: "${_eac2_taint_unreadable:=Could not read the kernel taint flags from /proc/sys/kernel/tainted.}"
: "${_eac2_attention_handheld:=Handheld device: EAC2 setup is not supported on handhelds, because kernel lockdown can break TDP and fan controls. No changes were made.}"
: "${_eac2_attention_secure_boot:=Secure Boot: enable it in the BIOS using the keys from your distribution.}"
: "${_eac2_attention_mok:=Machine Owner Keys: remove keys that are not well-known with mokutil.}"
: "${_eac2_attention_tpm:=TPM 2.0: enable it in the BIOS (often called fTPM, PTT or Security Device).}"
: "${_eac2_attention_measured_boot:=Measured boot: enable Secure Boot and TPM 2.0, and update the BIOS so the boot manager records its measurements.}"
: "${_eac2_attention_iommu:=IOMMU: enable VT-d (Intel) or AMD-Vi (AMD) in the BIOS, and remove IOMMU-off arguments from the kernel command line.}"
: "${_eac2_attention_lockdown:=Kernel lockdown: remove conflicting lockdown arguments; EAC2 needs lockdown=integrity.}"
: "${_eac2_attention_kexec:=Kexec: remove conflicting kexec arguments; EAC2 needs sysctl.kernel.kexec_load_disabled=1.}"
: "${_eac2_attention_bpf:=BPF LSM: use a kernel built with CONFIG_BPF_LSM and bpf in its LSM list.}"
: "${_eac2_attention_kernel_signature:=Kernel signature: boot a kernel signed by a well-known key.}"
: "${_eac2_attention_dkms:=DKMS modules: remove external DKMS/kmod drivers; EAC2 only accepts modules signed by well-known keys.}"
: "${_eac2_attention_modules:=Kernel modules: remove unsigned modules and modules signed by non-well-known keys.}"
: "${_eac2_attention_flatpak:=Flatpak helper: install the EAC Flatpak helper service while connected to the internet.}"
: "${_eac2_report_handheld:=EAC2 setup is not supported on handheld devices. Kernel lockdown can break TDP and fan controls, so no changes were made.}"
: "${_eac2_report_fail:=EAC2 setup needs your attention. Complete these items, then reboot and run this script again:}"
: "${_eac2_report_warn:=EAC2 checks passed, but note:}"
: "${_eac2_report_pending:=The kernel arguments are set for the next boot. Reboot, then run this script again to verify.}"
: "${_eac2_report_skip:=EAC2 checks completed, but some items could not be verified on this system. Review the terminal output.}"
: "${_eac2_report_success:=All EAC2 readiness checks passed.}"
: "${_eac2_err_rpm_ostree:=Unable to read the rpm-ostree kernel arguments.}"
: "${_eac2_err_grubby:=Unable to read the kernel arguments from grubby.}"
: "${_eac2_err_bootloader:=Unable to determine the bootloader. This script needs GRUB, systemd-boot with kernelstub, or an rpm-ostree system.}"
: "${_eac2_err_systemd_boot:=This script supports GRUB or kernelstub-managed systemd-boot. Add the EAC2 kernel arguments to /etc/kernel/cmdline manually for plain systemd-boot.}"
: "${_eac2_err_grub_old:=This GRUB version does not read /etc/default/grub.d. Update GRUB, then run this script again.}"
: "${_eac2_err_write_cfg:=Failed to write the GRUB drop-in file.}"
: "${_eac2_err_kernelstub:=Unable to update the kernel arguments through kernelstub.}"
: "${_eac2_err_cachyos_settings:=The CachyOS EAC setup tools are missing. Install or update cachyos-settings (1.4.4 or newer), then run this script again.}"
: "${_eac2_err_cachyos_driver:=CachyOS could not switch the NVIDIA driver from DKMS to the prebuilt kernel modules. Update the system, then run this script again.}"
: "${_eac2_err_cachyos_setup:=The CachyOS EAC setup did not complete. Review the terminal output, fix the reported issue, then run this script again.}"
: "${_eac2_err_cachyos_setup_mode:=The firmware is not in Setup Mode and there are no sbctl keys for eac-setup to add the CachyOS EAC CA with. Reboot into the firmware settings with 'systemctl reboot --firmware-setup', delete or reset the Secure Boot keys to enter Setup Mode (keep Secure Boot disabled), then run this script again.}"
: "${_eac2_attention_cachyos_status:=CachyOS EAC status: run 'sudo eac-setup' and fix the failed checks.}"
: "${_eac2_report_cachyos_pending:=The CachyOS EAC boot entry is ready. Boot it with 'sudo eac-setup boot' (or the 'Reboot into Easy Anti-Cheat' menu entry), then run this script again to verify the EAC kernel.}"
: "${_eac2_ublue_title:=Easy Anti-Cheat 2}"
: "${_eac2_ublue_confirm:=Replace the current NVIDIA driver with the signed Universal Blue driver? The open kernel modules require GTX 16xx, RTX 20xx or newer.}"
: "${_eac2_ublue_canceled:=Canceled, nothing was changed.}"
: "${_eac2_err_ublue_arch:=The Universal Blue NVIDIA driver is only available for x86_64 Fedora.}"
: "${_eac2_err_ublue_podman:=Unable to install podman, which is required to download the Universal Blue NVIDIA driver.}"
: "${_eac2_err_ublue_tools:=Required tools for the Universal Blue NVIDIA driver setup are missing.}"
: "${_eac2_err_ublue_key_download:=Could not download the Universal Blue signing key.}"
: "${_eac2_err_ublue_key_checksum:=The Universal Blue signing key has the wrong checksum. Remove /etc/pki/ublue/public_key.der and run this script again.}"
: "${_eac2_err_ublue_key_write:=Failed to install the Universal Blue signing key.}"
: "${_eac2_err_ublue_key_enroll:=Could not request enrollment of the Universal Blue signing key.}"
: "${_eac2_err_ublue_kernel_files:=The running kernel image or initramfs is missing under /boot, so the Universal Blue driver cannot be installed.}"
: "${_eac2_err_ublue_image:=Could not download or unpack the Universal Blue NVIDIA driver image.}"
: "${_eac2_err_ublue_package:=The Universal Blue NVIDIA driver download is incomplete or does not match a single kernel.}"
: "${_eac2_err_ublue_kernel_older:=Universal Blue has not built the driver for the running kernel yet. Try again in a day or two.}"
: "${_eac2_err_ublue_driver_older:=The downloaded Universal Blue NVIDIA driver is older than the installed one.}"
: "${_eac2_err_ublue_modules:=The downloaded Universal Blue NVIDIA kernel modules failed signature or kernel verification.}"
: "${_eac2_err_ublue_install:=Installing the Universal Blue NVIDIA driver failed. The previous kernel was kept as the default boot entry.}"
: "${_eac2_err_ublue_verify:=The installed Universal Blue NVIDIA driver did not pass verification. The previous kernel was kept as the default boot entry.}"
: "${_eac2_report_ublue_key_pending:=Universal Blue NVIDIA driver key enrollment requested. Reboot, enroll the key in MOK Manager with the password 'universalblue', then run this script again to install the signed driver.}"
: "${_eac2_report_ublue_pending:=The Universal Blue signed NVIDIA driver is installed for the next boot. Reboot, then run this script again to verify. Rerun this script after Fedora kernel updates.}"

# Epic's Linux setup steps:
# https://www.easy.ac/support/articles#linux-setup
# The well-known signing keys come from:
# https://onlineservices.epicgames.com/news/introducing-easy-anti-cheat-linux-v2
# The signer field reported by modinfo is the certificate CN, which for
# Universal Blue is "ublue kernel"; the full certificate subject (reported by
# sbverify) also contains "Universal Blue". Accept both spellings.
# CachyOS signs its EAC-capable kernel and systemd-boot with the certificate
# "CachyOS EAC CA" (https://wiki.cachyos.org/configuration/easy_anti_cheat/).
EAC2_WELL_KNOWN_KEYS='Canonical Ltd\. Master Certificate Authority|Fedora Secure Boot CA|Universal Blue|ublue[- ]kernel|Debian Secure Boot CA|openSUSE Secure Boot CA|SUSE Linux Enterprise Secure Boot CA|Rocky Linux Secure Boot Root CA|Microsoft (Corporation )?UEFI CA|AlmaLinux Secure Boot CA|CachyOS( EAC CA)?'
# Epic's helper service lets EAC configure and reach its system service from
# sandboxed launchers such as Flatpak, so install it on every distribution.
EAC2_FLATPAK_SETUP_URL='https://modules-cdn.eac-prod.on.epicgames.com/service/linux_x64/easyanticheat_eos_setup'
EAC2_CACHYOS_WIKI_URL='https://wiki.cachyos.org/configuration/easy_anti_cheat/'
# Universal Blue's prebuilt NVIDIA open modules are signed with a well-known
# key that Epic accepts, so standard Fedora systems can replace RPM Fusion's
# akmod/DKMS driver with them without building or signing modules locally.
# Method: https://deandark.me/FortniteOnLinux/
EAC2_UBLUE_KEY_PATH="${EAC2_UBLUE_KEY_PATH:-/etc/pki/ublue/public_key.der}"
EAC2_UBLUE_KEY_URL='https://raw.githubusercontent.com/ublue-os/akmods/main/certs/public_key.der'
EAC2_UBLUE_KEY_SHA256='4e5c68474cb133fd8984d9599762cece9100c3e6cd8a9709aeaabd85dd9e70d1'
EAC2_UBLUE_MOK_PASSWORD='universalblue'

EAC2_REQUIRED_ARGS=(
    lockdown=integrity
    iommu.passthrough=0
    intel_iommu=on
    sysctl.kernel.kexec_load_disabled=1
)
EAC2_CONFLICT_ARGS=(
    iommu=pt
    iommu.passthrough=1
    amd_iommu=pt
    lockdown=confidentiality
)
EAC2_IOMMU_OFF_ARGS=(
    iommu=off
    amd_iommu=off
    intel_iommu=off
)

EAC2_LIVE_ARGS=""
EAC2_NEXT_ARGS=""
EAC2_APPLIED_ARGS=""
EAC2_CHANGED=0
EAC2_PASS=0
EAC2_FAIL=0
EAC2_SKIP=0
EAC2_PENDING=0
EAC2_ATTENTION=()
EAC2_FLATPAK_SERVICE_ERROR=""
EAC2_FLATPAK_SERVICE_READY=0
EAC2_CACHYOS_DRIVER_ERROR=""
EAC2_CACHYOS_SETUP_ERROR=""
EAC2_CACHYOS_SETUP_BLOCKED=0
EAC2_CACHYOS_STATUS_READY=0
EAC2_UBLUE_KEY_PENDING=0
EAC2_UBLUE_REBOOT_REQUIRED=0
EAC2_UBLUE_KERNEL=""
EAC2_UBLUE_ERROR=""
EAC2_MODULES_DIR="${EAC2_MODULES_DIR:-/usr/lib/modules}"
EAC2_EFIVARS_DIR="${EAC2_EFIVARS_DIR:-/sys/firmware/efi/efivars}"
EAC2_SBCTL_KEYS_DIR="${EAC2_SBCTL_KEYS_DIR:-/var/lib/sbctl/keys}"
EAC2_BOOT_DIR="${EAC2_BOOT_DIR:-/boot}"

_eac2_read() {
    [[ -r "$1" ]] && cat "$1" 2>/dev/null || true
}

# App-menu and desktop launches often omit the sbin directories from PATH on
# Debian/Ubuntu, where update-grub and grub-mkconfig live. Resolve bootloader
# tools from the same directories an interactive root shell would search, so
# detection does not fail on a perfectly supported GRUB system.
EAC2_COMMAND_DIRS=(
    /usr/local/sbin
    /usr/local/bin
    /usr/sbin
    /usr/bin
    /sbin
    /bin
    /run/current-system/sw/bin
    /run/wrappers/bin
    /nix/var/nix/profiles/default/bin
)

_eac2_command() {
    local name="$1" dir path
    if path=$(type -P "$name" 2>/dev/null) && [[ -n "$path" ]]; then
        printf '%s\n' "$path"
        return 0
    fi
    for dir in "${EAC2_COMMAND_DIRS[@]}"; do
        if [[ -x "$dir/$name" ]]; then
            printf '%s\n' "$dir/$name"
            return 0
        fi
    done
    return 1
}

_eac2_has_arg() {
    local arg="$1" line="${2//$'\n'/ }"
    [[ " $line " == *" $arg "* ]]
}

# Print the kernel arguments of the next-boot entry the way root sees them.
# The absolute grubby path comes from _eac2_command, so the read also works
# when PATH lacks the sbin directories (Fedora 40 and older keeps grubby in
# /usr/sbin, which app-menu launches can omit). Returns 1 when grubby is
# missing or reads nothing.
_eac2_grubby_default_args() {
    local grubby_bin next
    grubby_bin=$(_eac2_command grubby 2>/dev/null) || return 1
    next=$(sudo_ "$grubby_bin" --info=DEFAULT 2>/dev/null |
        sed -n 's/^args=//p' |
        tr -d '"' |
        head -n1) || return 1
    [[ -n "$next" ]] || return 1
    printf '%s\n' "$next"
}

_eac2_pass() {
    printf '[PASS] %s\n' "$1"
    [[ -n "${2:-}" ]] && printf '       %s\n' "$2"
    EAC2_PASS=$((EAC2_PASS + 1))
}

_eac2_fail() {
    printf '[FAIL] %s\n' "$1"
    [[ -n "${2:-}" ]] && printf '       %s\n' "$2"
    EAC2_FAIL=$((EAC2_FAIL + 1))
    EAC2_ATTENTION+=("${3:-$1${2:+: $2}}")
}

_eac2_skip() {
    printf '[SKIP] %s\n' "$1"
    [[ -n "${2:-}" ]] && printf '       %s\n' "$2"
    EAC2_SKIP=$((EAC2_SKIP + 1))
}

_eac2_pending() {
    printf '[PENDING] %s\n' "$1"
    [[ -n "${2:-}" ]] && printf '       %s\n' "$2"
    EAC2_PENDING=$((EAC2_PENDING + 1))
}

_eac2_warn() {
    printf '[WARN] %s\n' "$1"
    [[ -n "${2:-}" ]] && printf '       %s\n' "$2"
    EAC2_ATTENTION+=("${3:-$1${2:+: $2}}")
}

_eac2_ubuntu_needs_lsm() {
    local major=0 minor=0
    IFS=. read -r major minor _ <<< "${VERSION_ID:-0.0}"
    [[ "$major" =~ ^[0-9]+$ ]] || major=0
    [[ "$minor" =~ ^[0-9]+$ ]] || minor=0
    (( major < 26 || (major == 26 && 10#$minor <= 4) ))
}

eac2_build_required_args() {
    EAC2_REQUIRED_ARGS=(
        lockdown=integrity
        iommu.passthrough=0
        intel_iommu=on
        sysctl.kernel.kexec_load_disabled=1
    )
    # Ubuntu 26.04 and older need the BPF LSM enabled explicitly; 26.10 and
    # newer already ship it in the kernel's default LSM list.
    if is_ubuntu && _eac2_ubuntu_needs_lsm; then
        EAC2_REQUIRED_ARGS+=(lsm=landlock,lockdown,yama,integrity,apparmor,bpf)
    fi
}

# EFI variables carry four attribute bytes followed by the value. Read the
# first value byte the same way eac-setup's secure_boot_state does.
_eac2_efi_variable_value() {
    local name="$1" var value
    for var in "$EAC2_EFIVARS_DIR/$name-"*; do
        [[ -e "$var" ]] || continue
        value=$(od -An -t u1 -j 4 -N 1 "$var" 2>/dev/null | tr -d '[:space:]')
        [[ "$value" =~ ^[0-9]+$ ]] || continue
        printf '%s\n' "$value"
        return 0
    done
    return 1
}

# Report 'enabled' when efivars or mokutil sees firmware Setup Mode, 'disabled'
# when a source was readable without Setup Mode, and fail when neither source
# could be read.
_eac2_setup_mode_state() {
    local value="" state=""
    if value=$(_eac2_efi_variable_value SetupMode) && [[ "$value" == "1" ]]; then
        printf 'enabled\n'
        return 0
    fi
    if command -v mokutil >/dev/null 2>&1; then
        # Keep any output; some mokutil builds exit non-zero even when they
        # report the state.
        state=$(mokutil --sb-state 2>&1 || true)
        if [[ "${state,,}" == *"setup mode"* ]]; then
            printf 'enabled\n'
            return 0
        fi
    fi
    [[ -n "$value" || -n "$state" ]] || return 1
    printf 'disabled\n'
}

eac2_secure_boot_enabled() {
    local state value
    if command -v mokutil >/dev/null 2>&1; then
        state=$(mokutil --sb-state 2>&1) || state=""
        if [[ "$state" == *"SecureBoot enabled"* &&
            "$state" != *"validation is disabled"* &&
            "$state" != *"Setup Mode"* ]]; then
            return 0
        fi
        [[ -n "$state" ]] && return 1
    fi

    value=$(_eac2_efi_variable_value SecureBoot) || return 1
    [[ "$value" == "1" ]]
}

eac2_is_cachyos_eac_kernel() {
    [[ "$(uname -r)" == *-cachyos-eac* ]]
}

eac2_require_untainted_kernel() {
    local tainted
    # CachyOS uses a separate linux-cachyos-eac boot entry with its own signed
    # modules. A tainted normal boot (for example from DKMS NVIDIA) does not
    # affect that entry, so only enforce this once the EAC kernel is running.
    if is_cachy && ! eac2_is_cachyos_eac_kernel; then
        return 0
    fi
    # On Fedora with NVIDIA, the Universal Blue driver replacement handles an
    # unsigned or RPM Fusion driver; the checks run again after that swap.
    if is_fedora && eac2_has_nvidia_gpu; then
        local modinfo_bin signer=""
        if modinfo_bin=$(_eac2_command modinfo 2>/dev/null); then
            signer=$("$modinfo_bin" -F signer nvidia 2>/dev/null || true)
        fi
        [[ "$signer" != "ublue kernel" ]] && return 0
    fi
    tainted=$(_eac2_read /proc/sys/kernel/tainted)
    [[ "$tainted" =~ ^[0-9]+$ ]] || die "$_eac2_taint_unreadable"
    (( tainted & 8192 )) || return 0
    die "$_eac2_tainted"
}

eac2_flatpak_service_installed() {
    (( EAC2_FLATPAK_SERVICE_READY )) && return 0
    [[ -x /usr/local/bin/easyanticheat_eos ]] &&
        [[ -d /var/lib/easyanticheat_eos ]] &&
        [[ -f /usr/lib/systemd/system/easyanticheat_eos.service ]] &&
        [[ -f /usr/lib/systemd/system/easyanticheat_eos.socket ]]
}

eac2_install_flatpak_service() {
    local base dir status=0

    EAC2_FLATPAK_SERVICE_ERROR=""
    base="${TEMPDIR:-$HOME/.cache/linuxtoys/tmp}"
    mkdir -p "$base" 2>/dev/null || {
        EAC2_FLATPAK_SERVICE_ERROR="tmpdir"
        return 1
    }
    dir=$(mktemp -d "$base/eac2.XXXXXX" 2>/dev/null) || {
        EAC2_FLATPAK_SERVICE_ERROR="tmpdir"
        return 1
    }

    if command -v curl >/dev/null 2>&1; then
        curl -fL --proto '=https' --proto-redir '=https' \
            --connect-timeout 15 --max-time 300 \
            --output "$dir/easyanticheat_eos_setup" \
            -- "$EAC2_FLATPAK_SETUP_URL" || status=1
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$dir/easyanticheat_eos_setup" "$EAC2_FLATPAK_SETUP_URL" || status=1
    else
        status=1
    fi

    if (( status == 0 )); then
        chmod +x "$dir/easyanticheat_eos_setup" || status=1
    fi
    if (( status == 0 )); then
        sudo_ "$dir/easyanticheat_eos_setup" install standalone || status=1
    fi
    rm -rf "$dir"

    if (( status != 0 )); then
        EAC2_FLATPAK_SERVICE_ERROR="install"
        eac2_flatpak_service_installed && return 0
        return 1
    fi
    EAC2_FLATPAK_SERVICE_READY=1
    return 0
}

# The checks verify the TPM event log and the kernel image through
# tpm2_eventlog and sbverify, which desktop systems such as Zorin and Ubuntu
# do not ship by default. Install the packages that provide them before the
# checks run, so a supported system is not stuck with unverifiable items;
# pkg_install resolves the distro mapping, and a failure aborts the script
# before anything was changed instead of leaving a half-installed state.
# gregOS and the other rpm-ostree images carry both tools in the image, and
# CachyOS owns these checks through eac-status, so neither needs this.
eac2_install_verification_tools() {
    local -a pkgs=(tpm2-tools)
    if is_debian || is_ubuntu; then
        pkgs+=(sbsigntool)
    else
        pkgs+=(sbsigntools)
    fi
    pkg_install "${pkgs[@]}"
}

eac2_dkms_modules() {
    command -v dkms >/dev/null 2>&1 || return 1
    dkms status 2>/dev/null
}

eac2_collect_next_args() {
    local next
    EAC2_LIVE_ARGS=$(_eac2_read /proc/cmdline)
    EAC2_NEXT_ARGS="$EAC2_LIVE_ARGS"

    if is_ostree; then
        if next=$(rpm-ostree kargs 2>/dev/null); then
            EAC2_NEXT_ARGS="$next"
        fi
    elif is_fedora || is_rhel || is_suse; then
        # Unprivileged grubby is unreliable: bootloader configuration is
        # root-owned on several Fedora/RHEL/SUSE variants, and grubby exits 0
        # even when it cannot read anything. Askpass has already succeeded at
        # this point, so read the entry as root through the resolved binary.
        next=$(_eac2_grubby_default_args) || next=""
        [[ -n "$next" ]] && EAC2_NEXT_ARGS="$next"
    else
        local cfg="/etc/default/grub.d/eac.cfg"
        if [[ -r "$cfg" ]]; then
            EAC2_NEXT_ARGS="$EAC2_LIVE_ARGS $(_eac2_read "$cfg")"
        fi
    fi
    if [[ -n "$EAC2_APPLIED_ARGS" ]]; then
        EAC2_NEXT_ARGS+=" $EAC2_APPLIED_ARGS"
    fi
}

eac2_next_has() {
    _eac2_has_arg "$1" "$EAC2_NEXT_ARGS"
}

eac2_live_has() {
    _eac2_has_arg "$1" "$EAC2_LIVE_ARGS"
}

eac2_arg_status() {
    local arg="$1"
    if eac2_live_has "$arg"; then
        printf 'live\n'
    elif eac2_next_has "$arg"; then
        printf 'pending\n'
    else
        printf 'missing\n'
    fi
}

eac2_is_handheld() {
    local vendor chassis
    if [[ -x /usr/libexec/hwsupport/handheld-hardware ]] &&
        /usr/libexec/hwsupport/handheld-hardware >/dev/null 2>&1; then
        return 0
    fi
    vendor=$(_eac2_read /sys/class/dmi/id/sys_vendor)
    chassis=$(_eac2_read /sys/class/dmi/id/chassis_type)
    [[ "$vendor" == "Valve" || "$chassis" =~ ^3[012]$ ]]
}

# Print the bootloader management interface this system uses:
#   skip         gregOS or a handheld; no kernel arguments are applied
#   cachy        CachyOS linux-cachyos-eac via eac-setup
#   ostree       rpm-ostree kargs
#   grubby       grubby (Fedora/RHEL/SUSE)
#   kernelstub   kernelstub-managed systemd-boot
#   grub         GRUB with /etc/default/grub.d support
#   grub-old     GRUB that ignores /etc/default/grub.d
#   systemd-boot plain systemd-boot, not supported by this script
#   none         no supported bootloader was found
# Mirrors the dispatch in eac2_apply so the early guard cannot disagree with the
# step that actually changes the kernel command line.
eac2_bootloader_mode() {
    local grub_mkconfig

    if is_gregos || eac2_is_handheld; then
        printf 'skip\n'
        return 0
    fi
    if is_cachy; then
        printf 'cachy\n'
        return 0
    fi
    if is_ostree; then
        printf 'ostree\n'
        return 0
    fi
    if is_fedora || is_rhel || is_suse; then
        printf 'grubby\n'
        return 0
    fi
    if _eac2_command kernelstub >/dev/null 2>&1; then
        printf 'kernelstub\n'
        return 0
    fi
    if _eac2_command update-grub >/dev/null 2>&1 ||
        _eac2_command grub-mkconfig >/dev/null 2>&1; then
        grub_mkconfig=$(_eac2_command grub-mkconfig) || grub_mkconfig=""
        if [[ -n "$grub_mkconfig" ]] &&
            ! grep -q 'grub\.d' "$grub_mkconfig" 2>/dev/null; then
            printf 'grub-old\n'
        else
            printf 'grub\n'
        fi
        return 0
    fi
    if _eac2_command bootctl >/dev/null 2>&1; then
        printf 'systemd-boot\n'
        return 0
    fi
    printf 'none\n'
}

# Fail before the Flatpak helper service is downloaded and installed when the
# kernel arguments could never be applied on this system.
eac2_require_supported_bootloader() {
    case "$(eac2_bootloader_mode)" in
        skip | cachy | ostree | kernelstub | grub) return 0 ;;
        grubby)
            # Fedora 40 and older install grubby under /usr/sbin, and
            # app-menu launches can omit the sbin directories from PATH.
            # Fail here with the grubby error instead of dying deep inside
            # the DEFAULT-entry read once the Flatpak service is installed.
            _eac2_command grubby >/dev/null 2>&1 || die "$_eac2_err_grubby"
            return 0
            ;;
        grub-old) die "$_eac2_err_grub_old" ;;
        systemd-boot) die "$_eac2_err_systemd_boot" ;;
        *) die "$_eac2_err_bootloader" ;;
    esac
}

eac2_needs_apply() {
    local arg
    for arg in "${EAC2_REQUIRED_ARGS[@]}"; do
        eac2_next_has "$arg" || return 0
    done
    if is_ostree || is_fedora || is_rhel || is_suse; then
        for arg in "${EAC2_CONFLICT_ARGS[@]}"; do
            eac2_next_has "$arg" && return 0
        done
    else
        # The GRUB drop-in may already contain the arguments while a previous
        # run failed before update-grub. Re-run the bootloader step until the
        # running kernel actually has them.
        for arg in "${EAC2_REQUIRED_ARGS[@]}"; do
            eac2_live_has "$arg" || return 0
        done
    fi
    return 1
}

eac2_apply_ostree() {
    local next add=() del=() arg
    next=$(rpm-ostree kargs 2>/dev/null) || die "$_eac2_err_rpm_ostree"
    EAC2_NEXT_ARGS="$next"

    for arg in "${EAC2_CONFLICT_ARGS[@]}"; do
        _eac2_has_arg "$arg" "$next" && del+=("$arg")
    done
    for arg in "${EAC2_REQUIRED_ARGS[@]}"; do
        _eac2_has_arg "$arg" "$next" || add+=("$arg")
    done

    if (( ${#del[@]} )); then
        kargs_rm "${del[@]}"
        EAC2_CHANGED=1
    fi
    if (( ${#add[@]} )); then
        kargs_add "${add[@]}"
        EAC2_CHANGED=1
    fi
    (( EAC2_CHANGED )) && EAC2_APPLIED_ARGS="${EAC2_REQUIRED_ARGS[*]}"
}

eac2_apply_grubby() {
    local next add=() del=() arg
    next=$(_eac2_grubby_default_args) || die "$_eac2_err_grubby"
    EAC2_NEXT_ARGS="$next"

    for arg in "${EAC2_CONFLICT_ARGS[@]}"; do
        _eac2_has_arg "$arg" "$next" && del+=("$arg")
    done
    for arg in "${EAC2_REQUIRED_ARGS[@]}"; do
        _eac2_has_arg "$arg" "$next" || add+=("$arg")
    done

    if (( ${#del[@]} )); then
        grubbyargs_rm "${del[*]}"
        EAC2_CHANGED=1
    fi
    if (( ${#add[@]} )); then
        grubbyargs_upd "${add[@]}"
        EAC2_CHANGED=1
    fi
    (( EAC2_CHANGED )) && EAC2_APPLIED_ARGS="${EAC2_REQUIRED_ARGS[*]}"
}

eac2_apply_grub_dropin() {
    local cfg="/etc/default/grub.d/eac.cfg"
    local grub_mkconfig wanted

    if _eac2_command kernelstub >/dev/null 2>&1 &&
        sudo_ bootctl is-installed >/dev/null 2>&1; then
        if ! kernelstubargs_upd "${EAC2_REQUIRED_ARGS[*]}"; then
            die "$_eac2_err_kernelstub"
        fi
        EAC2_APPLIED_ARGS="${EAC2_REQUIRED_ARGS[*]}"
        EAC2_NEXT_ARGS="$EAC2_LIVE_ARGS $EAC2_APPLIED_ARGS"
        EAC2_CHANGED=1
        return
    fi

    grub_mkconfig=$(_eac2_command grub-mkconfig) || grub_mkconfig=""
    if ! _eac2_command update-grub >/dev/null 2>&1 &&
        [[ -z "$grub_mkconfig" ]]; then
        die "$_eac2_err_bootloader"
    fi

    # Plain systemd-boot entries are regenerated by kernel-install, not by
    # bootloader_upd; writing a GRUB drop-in there would silently do nothing.
    if _eac2_command bootctl >/dev/null 2>&1 &&
        sudo_ bootctl is-installed >/dev/null 2>&1; then
        die "$_eac2_err_systemd_boot"
    fi

    # GRUB 2.12-1 and newer read /etc/default/grub.d on every distribution.
    # Older grub-mkconfig builds ignore the directory and would silently keep
    # booting without the arguments.
    if [[ -n "$grub_mkconfig" ]] &&
        ! grep -q 'grub\.d' "$grub_mkconfig" 2>/dev/null; then
        die "$_eac2_err_grub_old"
    fi

    wanted="GRUB_CMDLINE_LINUX_DEFAULT=\"\$GRUB_CMDLINE_LINUX_DEFAULT ${EAC2_REQUIRED_ARGS[*]}\""

    if [[ -f "$cfg" ]] && [[ "$(_eac2_read "$cfg")" == "$wanted" ]]; then
        # The drop-in is already correct. Regenerate the bootloader only when
        # the running kernel still lacks the arguments (a previous run may
        # have written the file but failed before update-grub).
        local arg missing=0
        for arg in "${EAC2_REQUIRED_ARGS[@]}"; do
            eac2_live_has "$arg" || missing=1
        done
        if (( missing )); then
            bootloader_upd
        fi
        return
    fi

    if [[ -f "$cfg" ]]; then
        prep_edit "$cfg"
    else
        prep_create "$cfg"
    fi
    printf '%s\n' "$wanted" | sudo_ tee "$cfg" >/dev/null || die "$_eac2_err_write_cfg: $cfg"
    _append_transmap "wrote $cfg"
    EAC2_CHANGED=1
    EAC2_APPLIED_ARGS="${EAC2_REQUIRED_ARGS[*]}"

    bootloader_upd
}

# CachyOS' prebuilt NVIDIA modules are named after the kernel package:
# linux-cachyos-nvidia-open, linux-cachyos-lts-nvidia-open, and so on.
# Arch's official prebuilt open modules are named nvidia-open/nvidia-open-lts
# instead, while the 580xx fallback follows the "<kernel>-nvidia-<flavor>"
# scheme. Return failure for any other kernel instead of guessing a name.
_eac2_cachyos_nvidia_module_package() {
    local kernel="$1" flavor="$2"
    case "$kernel:$flavor" in
        linux:open)
            printf 'nvidia-open\n'
            ;;
        linux-lts:open)
            printf 'nvidia-open-lts\n'
            ;;
        linux:*|linux-lts:*|linux-cachyos*:*)
            printf '%s-nvidia-%s\n' "$kernel" "$flavor"
            ;;
        *)
            return 1
            ;;
    esac
}

# Read the exact NVIDIA utils dependency from the sync database. CachyOS pins
# every prebuilt kernel module to one nvidia-utils version, so the normal
# kernels and the EAC kernel must agree before they can share a transaction.
_eac2_cachyos_nvidia_utils_dep() {
    LC_ALL=C pacman -Si "$1" 2>/dev/null | awk -F ': ' '
        $1 ~ /^Depends( On)?[[:space:]]*$/ {
            count = split($2, deps, " ")
            for (i = 1; i <= count; i++) {
                if (deps[i] ~ /^nvidia.*-utils=/) {
                    print deps[i]
                    exit
                }
            }
        }'
}

_eac2_cachyos_driver_fail() {
    printf 'CachyOS NVIDIA driver: %s\n' "$*" >&2
    EAC2_CACHYOS_DRIVER_ERROR="$_eac2_err_cachyos_driver"
    return 1
}

# eac-setup replaces nvidia-open-dkms/nvidia-580xx-dkms with its EAC kernel
# module. The prebuilt CachyOS module packages provide NVIDIA-MODULE too and
# conflict with the DKMS package, so install them for every installed kernel
# in one transaction first. --allowerasing (pacman --ask=4) answers the
# conflict question; --noconfirm alone declines the removal, and eac-setup
# would then leave every non-EAC kernel without a driver.
eac2_install_cachyos_nvidia_modules() {
    local installed kernel base package dep eac_dep flavor="" saw_kernel=0
    local -a modules=()
    local -A seen=()

    EAC2_CACHYOS_DRIVER_ERROR=""
    if ! installed=$(LC_ALL=C pacman -Qq 2>/dev/null); then
        _eac2_cachyos_driver_fail "could not read the installed package list."
        return 1
    fi
    if ! grep -qx 'nvidia-580xx-dkms' <<< "$installed" && ! grep -qx 'nvidia-open-dkms' <<< "$installed"; then
        return 0
    fi
    if grep -qx 'nvidia-580xx-dkms' <<< "$installed"; then
        flavor=580xx
    else
        flavor=open
    fi

    eac_dep=$(_eac2_cachyos_nvidia_utils_dep "linux-cachyos-eac-nvidia-$flavor")
    if [[ -z "$eac_dep" ]]; then
        _eac2_cachyos_driver_fail "package 'linux-cachyos-eac-nvidia-$flavor' is unavailable or does not pin nvidia-utils."
        return 1
    fi

    for base in "$EAC2_MODULES_DIR"/*/pkgbase; do
        [[ -r "$base" ]] || continue
        kernel=$(<"$base")
        [[ -n "$kernel" ]] || continue
        saw_kernel=1
        [[ "$kernel" != "linux-cachyos-eac" ]] || continue
        grep -Fxq "$kernel" <<< "$installed" || continue
        [[ -z "${seen[$kernel]:-}" ]] || continue
        seen[$kernel]=1
        package=$(_eac2_cachyos_nvidia_module_package "$kernel" "$flavor") || {
            _eac2_cachyos_driver_fail "no prebuilt NVIDIA module package is known for kernel '$kernel'."
            return 1
        }
        dep=$(_eac2_cachyos_nvidia_utils_dep "$package")
        if [[ -z "$dep" ]]; then
            _eac2_cachyos_driver_fail "package '$package' is unavailable for kernel '$kernel'."
            return 1
        fi
        if [[ "$dep" != "$eac_dep" ]]; then
            _eac2_cachyos_driver_fail "package '$package' pins '$dep', but the EAC module pins '$eac_dep'. Update the system so they match."
            return 1
        fi
        modules+=("$package")
    done

    if (( saw_kernel == 0 )); then
        _eac2_cachyos_driver_fail "no installed kernel package base was found under '$EAC2_MODULES_DIR'."
        return 1
    fi

    # An EAC-only host needs no other kernel module; eac-setup installs the
    # EAC module itself after removing the DKMS package.
    if (( ${#modules[@]} == 0 )); then
        return 0
    fi

    if ! pkg_install --allowerasing "${modules[@]}"; then
        _eac2_cachyos_driver_fail "failed to install the prebuilt NVIDIA modules: ${modules[*]}."
        return 1
    fi
    EAC2_CHANGED=1
    return 0
}

# CachyOS ships linux-cachyos-eac and a CachyOS-signed systemd-boot. Its
# eac-setup helper owns the Secure Boot key enrollment, the matching module
# packages, the separate EAC boot entry and its kernel command line, so
# LinuxToys delegates to it instead of adding the generic kernel arguments.
#
# eac-setup installs linux-cachyos-eac only after the Secure Boot key
# enrollment succeeds, which requires the firmware to be in Setup Mode. Keep
# the kernel installed up front so a pending enrollment does not leave the
# system without it; eac-setup's pacman --needed call then skips it. Never add
# linux-cachyos-eac-headers: CachyOS advises against headers for this kernel.
eac2_install_cachyos_eac_kernel() {
    pkg_exists linux-cachyos-eac
    if [[ ${#pkg_found[@]} -gt 0 ]]; then
        return 0
    fi
    pkg_install linux-cachyos-eac || return 1
    EAC2_CHANGED=1
}

# eac-setup installs sbctl and its other tools before enroll_keys, and only
# then installs the EAC kernel and runs its driver and boot-manager steps.
# Detect the enrollment dead end before eac-setup changes anything so a rerun
# can be blocked with the exact firmware step instead of producing a readiness
# report full of downstream failures.
eac2_cachyos_key_enrollment_ready() {
    local state
    if ! state=$(_eac2_setup_mode_state); then
        # The firmware state could not be read; let eac-setup decide.
        return 0
    fi
    [[ "$state" == "enabled" ]] && return 0
    [[ -f "$EAC2_SBCTL_KEYS_DIR/KEK/KEK.key" && -f "$EAC2_SBCTL_KEYS_DIR/db/db.key" ]]
}

eac2_apply_cachyos() {
    local setup

    EAC2_CACHYOS_SETUP_ERROR=""
    EAC2_CACHYOS_SETUP_BLOCKED=0
    # eac-setup installs its tooling before enroll_keys, so check the firmware
    # state first to keep a blocked run from installing packages or touching
    # the boot configuration.
    if ! eac2_cachyos_key_enrollment_ready; then
        EAC2_CACHYOS_SETUP_ERROR="$_eac2_err_cachyos_setup_mode"
        EAC2_CACHYOS_SETUP_BLOCKED=1
        return 1
    fi

    if ! setup=$(_eac2_command eac-setup); then
        pkg_install cachyos-settings || {
            EAC2_CACHYOS_SETUP_ERROR="$_eac2_err_cachyos_settings"
            return 1
        }
        if ! setup=$(_eac2_command eac-setup); then
            EAC2_CACHYOS_SETUP_ERROR="$_eac2_err_cachyos_settings"
            return 1
        fi
    fi

    # Replace a DKMS NVIDIA driver before eac-setup removes it. If the prebuilt
    # modules cannot cover every installed kernel, leave the system untouched
    # instead of ending up without a graphics driver.
    if ! eac2_install_cachyos_nvidia_modules; then
        EAC2_CACHYOS_SETUP_ERROR="${EAC2_CACHYOS_DRIVER_ERROR:-$_eac2_err_cachyos_setup}"
        return 1
    fi

    if ! eac2_install_cachyos_eac_kernel; then
        EAC2_CACHYOS_SETUP_ERROR="$_eac2_err_cachyos_setup"
        return 1
    fi

    if ! sudo_ "$setup" -y; then
        EAC2_CACHYOS_SETUP_ERROR="$_eac2_err_cachyos_setup"
        return 1
    fi
    EAC2_CHANGED=1
    return 0
}

eac2_has_nvidia_gpu() {
    local dev vendor class
    for dev in /sys/bus/pci/devices/*; do
        vendor=$(_eac2_read "$dev/vendor")
        class=$(_eac2_read "$dev/class")
        [[ "$vendor" == "0x10de" && "$class" == 0x03* ]] && return 0
    done
    return 1
}

eac2_ublue_download_key() {
    local key="$EAC2_UBLUE_KEY_PATH"
    local base dir tmp status=0

    if [[ -f "$key" ]]; then
        if printf '%s  %s\n' "$EAC2_UBLUE_KEY_SHA256" "$key" |
            sha256sum -c --quiet >/dev/null 2>&1; then
            return 0
        fi
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_checksum"
        return 1
    fi

    base="${TEMPDIR:-$HOME/.cache/linuxtoys/tmp}"
    mkdir -p "$base" 2>/dev/null || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_download"
        return 1
    }
    dir=$(mktemp -d "$base/eac2-ublue.XXXXXX" 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_download"
        return 1
    }
    tmp="$dir/public_key.der"
    if command -v curl >/dev/null 2>&1; then
        curl -fL --proto '=https' --proto-redir '=https' \
            --connect-timeout 15 --max-time 120 \
            --output "$tmp" -- "$EAC2_UBLUE_KEY_URL" || status=1
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$tmp" "$EAC2_UBLUE_KEY_URL" || status=1
    else
        status=1
    fi
    if (( status == 0 )) &&
        ! printf '%s  %s\n' "$EAC2_UBLUE_KEY_SHA256" "$tmp" |
            sha256sum -c --quiet >/dev/null 2>&1; then
        status=1
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_checksum"
    elif (( status != 0 )); then
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_download"
    fi
    if (( status == 0 )); then
        prep_create "$key"
        if ! sudo_ tee "$key" < "$tmp" >/dev/null; then
            EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_write"
            status=1
        else
            sudo_ chmod 644 "$key" >/dev/null 2>&1 || true
        fi
    fi
    rm -rf "$dir"
    return "$status"
}

# Ensure the Universal Blue signing key is installed and enrolled. Returns 0
# when the key is already enrolled; otherwise requests MOK enrollment (or notes
# the pending request) and returns 1 so the driver swap waits for the reboot.
eac2_ublue_ensure_key() {
    local key="$EAC2_UBLUE_KEY_PATH" mokutil_bin hash status

    eac2_ublue_download_key || return 1
    if ! mokutil_bin=$(_eac2_command mokutil 2>/dev/null); then
        pkg_install mokutil
        mokutil_bin=$(_eac2_command mokutil 2>/dev/null) || {
            EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: mokutil"
            return 1
        }
    fi

    status=$(sudo_ "$mokutil_bin" --test-key "$key" 2>&1 || true)
    case "$status" in
        *"is already enrolled"*)
            return 0
            ;;
        *"is already in the enrollment request"*)
            EAC2_UBLUE_KEY_PENDING=1
            return 1
            ;;
    esac

    hash=$(mktemp) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_enroll"
        return 1
    }
    chmod 600 "$hash" 2>/dev/null || true
    if ! sudo_ "$mokutil_bin" --generate-hash="$EAC2_UBLUE_MOK_PASSWORD" >"$hash" 2>/dev/null; then
        rm -f "$hash"
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_enroll"
        return 1
    fi
    if ! sudo_ "$mokutil_bin" --import "$key" --hash-file "$hash" </dev/null >/dev/null 2>&1; then
        rm -f "$hash"
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_key_enroll"
        return 1
    fi
    rm -f "$hash"
    EAC2_UBLUE_KEY_PENDING=1
    return 1
}

eac2_ublue_cleanup() {
    local podman_bin="${1:-}" container="${2:-}" folder="${3:-}"
    if [[ -n "$container" && -n "$podman_bin" ]]; then
        sudo_ "$podman_bin" rm -f "$container" >/dev/null 2>&1 || true
    fi
    if [[ -n "$folder" ]]; then
        rm -rf -- "$folder" 2>/dev/null ||
            sudo_ rm -rf -- "$folder" >/dev/null 2>&1 || true
    fi
}

_eac2_ublue_fail() {
    local message="$1" podman_bin="${2:-}" container="${3:-}" folder="${4:-}"
    eac2_ublue_cleanup "$podman_bin" "$container" "$folder"
    EAC2_UBLUE_ERROR="$message"
    return 1
}

# Replace the RPM Fusion NVIDIA driver with Universal Blue's prebuilt, signed
# open modules and the matching Fedora kernel in one DNF transaction. Mirrors
# the volunteer method at https://deandark.me/FortniteOnLinux/ while using the
# LinuxToys package guard, escalation and transaction helpers.
eac2_ublue_sync_driver() {
    local rpm_bin modinfo_bin podman_bin grubby_bin depmod_bin dracut_bin dnf_bin
    local rpm2cpio_bin cpio_bin chown_bin
    local old_kernel old_driver old_signer fedora image previous image_id
    local container="" folder="" tmpbase
    local kmod package version vermagic module new_kernel new_driver
    local signer installed_version status=0 old_default new_default
    local -a rpmfusion=() akmods_builds=() packages=() drivers=()
    local -a kernels=() modules=() actions=()

    EAC2_UBLUE_REBOOT_REQUIRED=0
    EAC2_UBLUE_KERNEL=""

    rpm_bin=$(_eac2_command rpm 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: rpm"
        return 1
    }
    modinfo_bin=$(_eac2_command modinfo 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: modinfo"
        return 1
    }
    grubby_bin=$(_eac2_command grubby 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: grubby"
        return 1
    }
    depmod_bin=$(_eac2_command depmod 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: depmod"
        return 1
    }
    dracut_bin=$(_eac2_command dracut 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: dracut"
        return 1
    }
    dnf_bin=$(_eac2_command dnf 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: dnf"
        return 1
    }
    rpm2cpio_bin=$(_eac2_command rpm2cpio 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: rpm2cpio"
        return 1
    }
    cpio_bin=$(_eac2_command cpio 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: cpio"
        return 1
    }
    chown_bin=$(_eac2_command chown 2>/dev/null) || chown_bin=chown

    old_kernel=$(uname -r)
    old_driver=$("$modinfo_bin" -F version nvidia 2>/dev/null || true)
    [[ -n "$old_driver" ]] || old_driver=none
    old_signer=$("$modinfo_bin" -F signer nvidia 2>/dev/null || true)
    fedora=$("$rpm_bin" -E %fedora 2>/dev/null || true)
    [[ "$fedora" =~ ^[0-9]+$ ]] || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_tools: fedora release"
        return 1
    }
    if [[ ! -f "$EAC2_BOOT_DIR/vmlinuz-$old_kernel" ||
        ! -f "$EAC2_BOOT_DIR/initramfs-$old_kernel.img" ]]; then
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_kernel_files"
        return 1
    fi

    mapfile -t rpmfusion < <("$rpm_bin" -qa --qf '%{NAME}\n' \
        'akmod-nvidia*' 'xorg-x11-drv-nvidia*' 2>/dev/null | sort -u)
    mapfile -t akmods_builds < <("$rpm_bin" -qa --qf '%{NAME}\n' \
        'kmod-nvidia-*' 2>/dev/null | sort -u)
    if (( ${#rpmfusion[@]} )); then
        if ! question "$_eac2_ublue_title" \
            "The following NVIDIA packages will be removed: ${rpmfusion[*]}."$'\n\n'"$_eac2_ublue_confirm" 420 260; then
            die "$_eac2_ublue_canceled"
        fi
    elif [[ "$old_driver" != none && "$old_signer" != "ublue kernel" ]]; then
        if ! question "$_eac2_ublue_title" "$_eac2_ublue_confirm" 420 240; then
            die "$_eac2_ublue_canceled"
        fi
    fi
    rpmfusion+=("${akmods_builds[@]}")

    if ! podman_bin=$(_eac2_command podman 2>/dev/null); then
        pkg_install podman || {
            EAC2_UBLUE_ERROR="$_eac2_err_ublue_podman"
            return 1
        }
        podman_bin=$(_eac2_command podman 2>/dev/null) || {
            EAC2_UBLUE_ERROR="$_eac2_err_ublue_podman"
            return 1
        }
    fi

    tmpbase="/var/tmp"
    if [[ ! -w "$tmpbase" ]]; then
        tmpbase="${TEMPDIR:-$HOME/.cache/linuxtoys/tmp}"
        mkdir -p "$tmpbase" 2>/dev/null || {
            EAC2_UBLUE_ERROR="$_eac2_err_ublue_image"
            return 1
        }
    fi
    folder=$(mktemp -d "$tmpbase/linuxtoys-ublue.XXXXXX" 2>/dev/null) || {
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_image"
        return 1
    }

    image="ghcr.io/ublue-os/akmods-nvidia-open:main-$fedora"
    printf 'Checking for new Universal Blue NVIDIA drivers on ghcr.io.\n'
    previous=$(sudo_ "$podman_bin" image inspect --format '{{.Id}}' "$image" 2>/dev/null || true)
    if ! sudo_ "$podman_bin" pull "$image"; then
        _eac2_ublue_fail "$_eac2_err_ublue_image" "$podman_bin" "$container" "$folder"
        return 1
    fi
    if ! image_id=$(sudo_ "$podman_bin" image inspect --format '{{.Id}}' "$image" 2>/dev/null); then
        _eac2_ublue_fail "$_eac2_err_ublue_image" "$podman_bin" "$container" "$folder"
        return 1
    fi
    if [[ -n "$previous" && "$previous" != "$image_id" ]]; then
        sudo_ "$podman_bin" rmi "$previous" >/dev/null 2>&1 || true
    fi
    if ! container=$(sudo_ "$podman_bin" create "$image" /bin/true 2>/dev/null); then
        _eac2_ublue_fail "$_eac2_err_ublue_image" "$podman_bin" "$container" "$folder"
        return 1
    fi
    if ! sudo_ "$podman_bin" cp "$container:/rpms" "$folder/" >/dev/null; then
        _eac2_ublue_fail "$_eac2_err_ublue_image" "$podman_bin" "$container" "$folder"
        return 1
    fi
    sudo_ "$chown_bin" -R "$(id -u):$(id -g)" "$folder/rpms" >/dev/null 2>&1 || true

    packages=("$folder"/rpms/kmods/kmod-nvidia-*.rpm)
    if (( ${#packages[@]} != 1 )) || [[ ! -f "${packages[0]}" ]]; then
        _eac2_ublue_fail "$_eac2_err_ublue_package" "$podman_bin" "$container" "$folder"
        return 1
    fi
    kmod="${packages[0]}"

    new_kernel=$("$rpm_bin" -qpl "$kmod" 2>/dev/null |
        sed -nE 's@^/(usr/)?lib/modules/([^/]+)/.*nvidia\.ko(\..*)?$@\2@p' | sort -u)
    new_driver=$("$rpm_bin" -qp --qf '%{VERSION}' "$kmod" 2>/dev/null || true)
    if [[ "$("$rpm_bin" -qp --qf '%{NAME}' "$kmod" 2>/dev/null)" != "kmod-nvidia" ]] ||
        [[ ! "$new_kernel" =~ ^[0-9][A-Za-z0-9._+-]*\.x86_64$ ]] ||
        [[ -z "$new_driver" ]]; then
        _eac2_ublue_fail "$_eac2_err_ublue_package" "$podman_bin" "$container" "$folder"
        return 1
    fi

    printf 'Current kernel: %s\nNew kernel:     %s\nCurrent NVIDIA: %s\nNew NVIDIA:     %s\n' \
        "$old_kernel" "$new_kernel" "$old_driver" "$new_driver"

    if [[ "$(printf '%s\n' "$old_kernel" "$new_kernel" | sort -V | tail -n1)" != "$new_kernel" ]]; then
        _eac2_ublue_fail "$_eac2_err_ublue_kernel_older" "$podman_bin" "$container" "$folder"
        return 1
    fi
    if [[ "$old_signer" == "ublue kernel" ]] &&
        [[ "$(printf '%s\n' "$old_driver" "$new_driver" | sort -V | tail -n1)" != "$new_driver" ]]; then
        _eac2_ublue_fail "$_eac2_err_ublue_driver_older" "$podman_bin" "$container" "$folder"
        return 1
    fi
    if [[ "$old_kernel" == "$new_kernel" && "$old_driver" == "$new_driver" &&
        "$old_signer" == "ublue kernel" ]]; then
        printf 'Already using the Universal Blue NVIDIA driver for kernel %s.\n' "$new_kernel"
        eac2_ublue_cleanup "$podman_bin" "$container" "$folder"
        return 0
    fi

    drivers=("$folder"/rpms/nvidia/*.rpm)
    if (( ${#drivers[@]} == 0 )) || [[ ! -f "${drivers[0]}" ]]; then
        _eac2_ublue_fail "$_eac2_err_ublue_package" "$podman_bin" "$container" "$folder"
        return 1
    fi
    for package in "${drivers[@]}"; do
        version=$("$rpm_bin" -qp --qf '%{VERSION}' "$package" 2>/dev/null || true)
        if [[ "$version" != "$new_driver" ]]; then
            _eac2_ublue_fail "$_eac2_err_ublue_package" "$podman_bin" "$container" "$folder"
            return 1
        fi
    done

    mkdir -p "$folder/inspect" || {
        _eac2_ublue_fail "$_eac2_err_ublue_image" "$podman_bin" "$container" "$folder"
        return 1
    }
    if ! (cd "$folder/inspect" &&
        "$rpm2cpio_bin" "$kmod" |
        "$cpio_bin" -idm --quiet --no-absolute-filenames); then
        _eac2_ublue_fail "$_eac2_err_ublue_package" "$podman_bin" "$container" "$folder"
        return 1
    fi
    mapfile -d '' -t modules < <(find "$folder/inspect" -type f -name 'nvidia*.ko*' -print0)
    if (( ${#modules[@]} != 5 )); then
        _eac2_ublue_fail "$_eac2_err_ublue_modules" "$podman_bin" "$container" "$folder"
        return 1
    fi
    for module in "${modules[@]}"; do
        if [[ "$("$modinfo_bin" -F signer "$module" 2>/dev/null || true)" != "ublue kernel" ]]; then
            _eac2_ublue_fail "$_eac2_err_ublue_modules" "$podman_bin" "$container" "$folder"
            return 1
        fi
        vermagic=$("$modinfo_bin" -F vermagic "$module" 2>/dev/null || true)
        if [[ "$vermagic" != "$new_kernel "* ]]; then
            _eac2_ublue_fail "$_eac2_err_ublue_modules" "$podman_bin" "$container" "$folder"
            return 1
        fi
    done

    kernels=(
        "kernel-$new_kernel"
        "kernel-core-$new_kernel"
        "kernel-modules-core-$new_kernel"
        "kernel-modules-$new_kernel"
    )
    if "$rpm_bin" -q "kernel-modules-extra-$old_kernel" >/dev/null 2>&1; then
        kernels+=("kernel-modules-extra-$new_kernel")
    fi

    actions=(--action=install "${kernels[@]}" "$kmod" "${drivers[@]}" nvidia-driver-selinux)
    if (( ${#rpmfusion[@]} )); then
        actions+=(--action=remove "${rpmfusion[@]}")
    fi

    printf 'Installing the kernel and Universal Blue NVIDIA drivers, do not reboot yet.\n'
    askpass
    runner_lock "package-transaction"
    dnf_transaction sudo_ "$dnf_bin" --refresh --setopt=installonly_limit=0 \
        '--setopt=disable_excludes=fedora,updates*' \
        '--disable-repo=rpmfusion-nonfree*' \
        --repofrompath="fedora-nvidia,https://negativo17.org/repos/nvidia/fedora-$fedora/x86_64/" \
        --setopt="fedora-nvidia.gpgkey=https://negativo17.org/repos/RPM-GPG-KEY-slaanesh" \
        -y do --allowerasing "${actions[@]}" || status=$?
    runner_unlock
    if (( status != 0 )); then
        _eac2_ublue_fail "$_eac2_err_ublue_install" "$podman_bin" "$container" "$folder"
        return 1
    fi

    old_default="$EAC2_BOOT_DIR/vmlinuz-$old_kernel"
    new_default="$EAC2_BOOT_DIR/vmlinuz-$new_kernel"
    # Keep the old kernel as default until the new driver is verified, so a
    # failed install never strands the system on a kernel without a driver.
    sudo_ "$grubby_bin" --set-default "$old_default" >/dev/null 2>&1 || true
    if ! sudo_ "$depmod_bin" -a "$new_kernel"; then
        _eac2_ublue_fail "$_eac2_err_ublue_verify" "$podman_bin" "$container" "$folder"
        return 1
    fi
    signer=$("$modinfo_bin" -k "$new_kernel" -F signer nvidia 2>/dev/null || true)
    installed_version=$("$modinfo_bin" -k "$new_kernel" -F version nvidia 2>/dev/null || true)
    if [[ "$signer" != "ublue kernel" || "$installed_version" != "$new_driver" ]]; then
        _eac2_ublue_fail "$_eac2_err_ublue_verify" "$podman_bin" "$container" "$folder"
        return 1
    fi
    if ! sudo_ "$dracut_bin" --force --kver "$new_kernel"; then
        _eac2_ublue_fail "$_eac2_err_ublue_verify" "$podman_bin" "$container" "$folder"
        return 1
    fi
    if ! sudo_ "$grubby_bin" --set-default "$new_default"; then
        _eac2_ublue_fail "$_eac2_err_ublue_verify" "$podman_bin" "$container" "$folder"
        return 1
    fi

    eac2_ublue_cleanup "$podman_bin" "$container" "$folder"
    EAC2_CHANGED=1
    EAC2_UBLUE_REBOOT_REQUIRED=1
    EAC2_UBLUE_KERNEL="$new_kernel"
    printf 'Universal Blue NVIDIA driver %s installed for kernel %s.\n' \
        "$new_driver" "$new_kernel"
    return 0
}

eac2_apply_ublue_driver() {
    EAC2_UBLUE_ERROR=""
    EAC2_UBLUE_KEY_PENDING=0
    EAC2_UBLUE_REBOOT_REQUIRED=0
    EAC2_UBLUE_KERNEL=""
    is_fedora || return 0
    eac2_has_nvidia_gpu || return 0
    # With Secure Boot off the MOK key cannot protect the modules and EAC2's
    # readiness check already reports the firmware item; avoid swapping the
    # driver before Secure Boot is enabled.
    eac2_secure_boot_enabled || return 0
    if [[ "$(uname -m)" != "x86_64" ]]; then
        EAC2_UBLUE_ERROR="$_eac2_err_ublue_arch"
        return 1
    fi
    eac2_ublue_ensure_key || return 1
    eac2_ublue_sync_driver
}

eac2_check_ublue_driver() {
    if [[ -n "$EAC2_UBLUE_ERROR" ]]; then
        _eac2_fail "Universal Blue NVIDIA driver" "$EAC2_UBLUE_ERROR" "$EAC2_UBLUE_ERROR"
    elif (( EAC2_UBLUE_KEY_PENDING )); then
        _eac2_pending "Universal Blue NVIDIA driver key" "$_eac2_report_ublue_key_pending"
    elif (( EAC2_UBLUE_REBOOT_REQUIRED )); then
        _eac2_pending "Universal Blue NVIDIA driver" "$_eac2_report_ublue_pending"
    fi
}

eac2_apply() {
    # gregOS ships the EAC2 kernel arguments with the image. Do not stage a
    # redundant rpm-ostree deployment there; setup is limited to the Flatpak
    # helper service and the readiness checks.
    is_gregos && return 0

    eac2_is_handheld && return 0
    if is_cachy; then
        eac2_apply_cachyos
        return
    fi

    eac2_build_required_args
    eac2_collect_next_args
    if is_fedora; then
        eac2_apply_ublue_driver
    fi
    eac2_needs_apply || return 0

    if is_ostree; then
        eac2_apply_ostree
    elif is_fedora || is_rhel || is_suse; then
        eac2_apply_grubby
    else
        eac2_apply_grub_dropin
    fi
}

eac2_check_secure_boot() {
    local state=""
    if eac2_secure_boot_enabled; then
        _eac2_pass "Secure Boot enabled"
        return
    fi
    if command -v mokutil >/dev/null 2>&1; then
        state=$(mokutil --sb-state 2>&1 || true)
    fi
    _eac2_fail "Secure Boot enabled" \
        "Enable Secure Boot in your BIOS. Use your distribution's keys, not self-signed keys you generated yourself.${state:+ mokutil says: ${state//$'\n'/ }}" \
        "$_eac2_attention_secure_boot"
}

eac2_check_mok() {
    local mok_dir status subject unknown=() der name
    command -v mokutil >/dev/null 2>&1 || { _eac2_skip "Only well-known Machine Owner Keys" "mokutil is not installed."; return; }
    command -v openssl >/dev/null 2>&1 || { _eac2_skip "Only well-known Machine Owner Keys" "openssl is not installed."; return; }

    mok_dir=$(mktemp -d) || { _eac2_skip "Only well-known Machine Owner Keys" "Could not create a temporary directory."; return; }
    (
        cd "$mok_dir" || exit 1
        sudo_ mokutil --export >/dev/null 2>&1
    )
    status=$?
    if (( status != 0 )); then
        rm -rf "$mok_dir"
        _eac2_skip "Only well-known Machine Owner Keys" "Could not read the enrolled keys."
        return
    fi
    sudo_ chmod 644 "$mok_dir"/MOK-*.der 2>/dev/null || true

    for der in "$mok_dir"/MOK-*.der; do
        [[ -e "$der" ]] || continue
        subject=$(openssl x509 -inform DER -in "$der" -noout -subject -issuer 2>/dev/null)
        if ! grep -Eq "$EAC2_WELL_KNOWN_KEYS" <<< "$subject"; then
            name=$(sed -n 's/.*CN *= *//p' <<< "$subject" | head -n1)
            unknown+=("${name:-$der}")
        fi
    done
    rm -rf "$mok_dir"

    if (( ${#unknown[@]} )); then
        _eac2_fail "Only well-known Machine Owner Keys" \
            "Enrolled keys that EAC2 does not recognize: ${unknown[*]}. Remove them if they are not required to boot this system." \
            "$_eac2_attention_mok"
    else
        _eac2_pass "Only well-known Machine Owner Keys"
    fi
}

eac2_check_tpm() {
    local version
    version=$(_eac2_read /sys/class/tpm/tpm0/tpm_version_major)
    if [[ "$version" == "2" ]]; then
        _eac2_pass "TPM 2.0"
    elif [[ -e /sys/class/tpm/tpm0 ]]; then
        _eac2_fail "TPM 2.0" "A TPM was found, but it is not version 2.0." "$_eac2_attention_tpm"
    else
        _eac2_fail "TPM 2.0" "No TPM found. Enable TPM 2.0 in your BIOS (often called fTPM, PTT or Security Device)." "$_eac2_attention_tpm"
    fi
}

# /sys/kernel/security/tpm0/binary_bios_measurements is a sysfs file whose
# reported size is always 0, and it is normally root:tss 0440. Test for data by
# reading one byte, through sudo_ when the session user cannot read it.
_eac2_tpm_eventlog_has_data() {
    local log="$1" bytes
    if [[ -r "$log" ]]; then
        bytes=$(dd if="$log" bs=1 count=1 2>/dev/null | wc -c)
    else
        bytes=$(sudo_ dd if="$log" bs=1 count=1 2>/dev/null | wc -c)
    fi
    (( bytes > 0 ))
}

eac2_check_measured_boot() {
    local log="${EAC2_TPM_EVENTLOG:-/sys/kernel/security/tpm0/binary_bios_measurements}"
    local events tool
    if [[ ! -e "$log" ]] || ! _eac2_tpm_eventlog_has_data "$log"; then
        _eac2_fail "Measured boot" "No TPM boot measurements found. Enable TPM 2.0 and Secure Boot, update your BIOS, and make sure the bootloader measures the boot." "$_eac2_attention_measured_boot"
        return
    fi
    if ! tool=$(_eac2_command tpm2_eventlog); then
        _eac2_skip "Measured boot" "TPM boot measurements are present, but tpm2_eventlog is not installed to verify the boot manager entries."
        return
    fi
    if events=$(sudo_ "$tool" "$log" 2>/dev/null); then
        if grep -Eq '^[[:space:]]*PCRIndex: (8|9|11|12)$' <<< "$events"; then
            _eac2_pass "Measured boot" "The boot manager recorded its measurements."
        else
            _eac2_fail "Measured boot" "The firmware measured the boot, but the boot manager did not." "$_eac2_attention_measured_boot"
        fi
        return
    fi
    _eac2_pass "Measured boot" "TPM boot measurements are present; the event log could not be decoded."
}

eac2_check_iommu() {
    local off=() conflict=() states=() missing=() arg state
    local iommu_devices=0 intel=0

    for arg in "${EAC2_IOMMU_OFF_ARGS[@]}"; do
        eac2_next_has "$arg" && off+=("$arg")
    done
    for arg in iommu=pt iommu.passthrough=1 amd_iommu=pt; do
        eac2_next_has "$arg" && conflict+=("$arg")
    done
    for arg in iommu.passthrough=0 intel_iommu=on; do
        state=$(eac2_arg_status "$arg")
        case "$state" in
            live) ;;
            pending) states+=("pending") ;;
            *) missing+=("$arg") ;;
        esac
    done
    compgen -G "/sys/class/iommu/*" >/dev/null && iommu_devices=1
    grep -q GenuineIntel /proc/cpuinfo 2>/dev/null && intel=1

    if (( ${#off[@]} )); then
        _eac2_fail "IOMMU enabled, passthrough disabled" \
            "The IOMMU is turned off with ${off[*]}. Remove those arguments only if you are sure your hardware supports the IOMMU." \
            "$_eac2_attention_iommu"
    elif (( ! iommu_devices )) && (( intel )); then
        _eac2_fail "IOMMU enabled, passthrough disabled" "Enable VT-d in your BIOS." "$_eac2_attention_iommu"
    elif (( ! iommu_devices )); then
        _eac2_fail "IOMMU enabled, passthrough disabled" "Enable IOMMU (AMD-Vi) in your BIOS." "$_eac2_attention_iommu"
    elif (( ${#conflict[@]} )); then
        _eac2_fail "IOMMU enabled, passthrough disabled" "Passthrough is on (${conflict[*]})." "$_eac2_attention_iommu"
    elif (( ${#missing[@]} )); then
        _eac2_fail "IOMMU enabled, passthrough disabled" "EAC2 needs ${missing[*]} on the kernel command line." "$_eac2_attention_iommu"
    elif (( ${#states[@]} )); then
        _eac2_pending "IOMMU enabled, passthrough disabled" "The IOMMU arguments are set for the next boot."
    else
        _eac2_pass "IOMMU enabled, passthrough disabled"
    fi
}

eac2_check_lockdown() {
    local mode state
    mode=$(sed -n 's/.*\[\(.*\)\].*/\1/p' /sys/kernel/security/lockdown 2>/dev/null)
    state=$(eac2_arg_status lockdown=integrity)

    if [[ "$mode" == "integrity" ]]; then
        case "$state" in
            live) _eac2_pass "Kernel lockdown integrity mode" "Lockdown mode is 'integrity'." ;;
            pending) _eac2_pending "Kernel lockdown integrity mode" "Lockdown is active, but EAC2 also needs lockdown=integrity on the kernel command line." ;;
            *) _eac2_fail "Kernel lockdown integrity mode" "Lockdown is active, but EAC2 also needs lockdown=integrity on the kernel command line." "$_eac2_attention_lockdown" ;;
        esac
    elif [[ "$mode" == "confidentiality" ]] && [[ "$state" == "pending" ]]; then
        _eac2_pending "Kernel lockdown integrity mode" "Lockdown mode is 'confidentiality' on this boot; lockdown=integrity is set for the next boot."
    elif [[ "$mode" == "confidentiality" ]]; then
        _eac2_fail "Kernel lockdown integrity mode" "Lockdown mode is 'confidentiality', but EAC2 needs exactly 'integrity'." "$_eac2_attention_lockdown"
    elif [[ "$state" == "pending" ]]; then
        _eac2_pending "Kernel lockdown integrity mode" "Lockdown mode is '${mode:-unavailable}'. lockdown=integrity is set for the next boot."
    else
        _eac2_fail "Kernel lockdown integrity mode" "Lockdown mode is '${mode:-unavailable}'. EAC2 needs lockdown=integrity on the kernel command line." "$_eac2_attention_lockdown"
    fi
}

eac2_check_kexec() {
    local value state
    value=$(_eac2_read /proc/sys/kernel/kexec_load_disabled)
    state=$(eac2_arg_status sysctl.kernel.kexec_load_disabled=1)

    if [[ -z "$value" ]]; then
        _eac2_fail "Kexec disabled" "This kernel has no kexec_load_disabled sysctl, which EAC2 needs to read." "$_eac2_attention_kexec"
    elif [[ "$value" == "1" ]] && [[ "$state" == "live" ]]; then
        _eac2_pass "Kexec disabled"
    elif [[ "$state" == "pending" ]]; then
        _eac2_pending "Kexec disabled" "The kexec argument is set for the next boot."
    elif [[ "$value" == "1" ]]; then
        _eac2_fail "Kexec disabled" "Kexec is disabled, but EAC2 also needs sysctl.kernel.kexec_load_disabled=1 on the kernel command line." "$_eac2_attention_kexec"
    else
        _eac2_fail "Kexec disabled" "Kexec is enabled. EAC2 needs sysctl.kernel.kexec_load_disabled=1 on the kernel command line." "$_eac2_attention_kexec"
    fi
}

eac2_check_bpf() {
    local lsms state=missing arg
    lsms=$(_eac2_read /sys/kernel/security/lsm)
    if [[ ",${lsms// /}," == *,bpf,* ]]; then
        _eac2_pass "BPF LSM active"
        return
    fi
    for arg in "${EAC2_REQUIRED_ARGS[@]}"; do
        [[ "$arg" == lsm=* ]] || continue
        [[ "$(eac2_arg_status "$arg")" == "pending" ]] && state=pending
    done
    if [[ "$state" == "pending" ]]; then
        _eac2_pending "BPF LSM active" "The BPF LSM argument is set for the next boot."
    elif [[ -z "$lsms" ]]; then
        _eac2_fail "BPF LSM active" "Could not read the active LSMs from /sys/kernel/security/lsm." "$_eac2_attention_bpf"
    else
        _eac2_fail "BPF LSM active" "Active LSMs: ${lsms}. This kernel needs CONFIG_BPF_LSM and bpf in its LSM list." "$_eac2_attention_bpf"
    fi
}

# Locate the image of the running kernel. Fedora, RHEL, SUSE and gregOS keep
# it at /usr/lib/modules/<release>/vmlinuz and make it world-readable, while
# Debian and Arch install it under /boot. Ubuntu and Zorin ship
# /boot/vmlinuz-<release> as mode 0600, so an unprivileged search finds
# nothing even on a perfectly supported system, and sbverify could not read
# the image either. When no candidate is readable, re-probe the same list
# through the root helper; askpass has already succeeded by the time the
# checks run. EAC2_KERNEL_RELEASE overrides the running release for tests.
eac2_find_kernel_image() {
    local release="${EAC2_KERNEL_RELEASE:-$(uname -r)}"
    local -a candidates=(
        "/lib/modules/$release/vmlinuz"
        "/boot/vmlinuz-$release"
        "/boot/vmlinuz-linux"
    )
    local kernel
    for kernel in "${candidates[@]}"; do
        [[ -r "$kernel" ]] && { printf '%s\n' "$kernel"; return 0; }
    done
    # Root-owned images (Ubuntu 0600) are invisible to the unprivileged test.
    for kernel in "${candidates[@]}"; do
        sudo_ test -r "$kernel" && { printf '%s\n' "$kernel"; return 0; }
    done
    return 1
}

eac2_check_kernel_signature() {
    local kernel signers signer_name
    command -v sbverify >/dev/null 2>&1 || { _eac2_skip "Signed kernel" "sbverify is not installed."; return; }

    if ! kernel=$(eac2_find_kernel_image); then
        _eac2_fail "Signed kernel" "Could not find the running kernel image." "$_eac2_attention_kernel_signature"
        return
    fi

    if ! signers=$(sudo_ sbverify --list "$kernel" 2>&1); then
        _eac2_fail "Signed kernel" "Could not read the kernel's signatures." "$_eac2_attention_kernel_signature"
        return
    fi
    if ! grep -q 'subject:' <<< "$signers"; then
        _eac2_fail "Signed kernel" "Kernel $(uname -r) is not signed." "$_eac2_attention_kernel_signature"
        return
    fi
    if grep -Eq "$EAC2_WELL_KNOWN_KEYS" <<< "$signers"; then
        signer_name=$(sed -n 's|.*/CN=\([^/]*\).*|\1|p' <<< "$signers" | head -n1)
        _eac2_pass "Signed kernel" "Kernel $(uname -r) is signed by '${signer_name:-a well-known key}'."
    else
        signer_name=$(sed -n 's|.*/CN=\([^/]*\).*|\1|p' <<< "$signers" | head -n1)
        _eac2_fail "Signed kernel" "Kernel $(uname -r) is signed by '${signer_name:-an unknown key}', which is not a well-known key." "$_eac2_attention_kernel_signature"
    fi
}

eac2_check_dkms() {
    local dkms_out
    if dkms_out=$(eac2_dkms_modules) && [[ -n "$dkms_out" ]]; then
        _eac2_warn "External DKMS modules installed" \
            "$dkms_out — EAC2 only accepts modules signed by a well-known key. Remove the external DKMS driver if you want to play protected games." \
            "$_eac2_attention_dkms"
    fi
}

eac2_check_modules() {
    local tainted modules=0 unsigned=() external=() mod file signer
    if (( EAC2_UBLUE_REBOOT_REQUIRED )); then
        _eac2_pending "Signed kernel modules" "The Universal Blue signed driver is installed for the next boot."
        return
    fi
    if ! eac2_secure_boot_enabled; then
        _eac2_skip "Signed kernel modules" "Secure Boot is off, so module signatures cannot be verified."
        return
    fi
    command -v modinfo >/dev/null 2>&1 || { _eac2_skip "Signed kernel modules" "modinfo is not installed."; return; }
    tainted=$(_eac2_read /proc/sys/kernel/tainted)
    if [[ -z "$tainted" ]]; then
        _eac2_fail "Signed kernel modules" "Could not read the kernel taint flags from /proc/sys/kernel/tainted." "$_eac2_attention_modules"
        return
    fi
    if (( tainted & 8192 )); then
        _eac2_fail "Signed kernel modules" "An unsigned module was loaded during this boot. Reboot after removing the external driver." "$_eac2_attention_modules"
        return
    fi

    while read -r mod _; do
        [[ -n "$mod" ]] || continue
        modules=$((modules + 1))
        if [[ "$(cat "/sys/module/$mod/taint" 2>/dev/null)" == *E* ]]; then
            unsigned+=("$mod")
        fi
        file=$(modinfo -F filename "$mod" 2>/dev/null) || continue
        case "$file" in
            */updates/* | */extra/* | */dkms/*)
                signer=$(modinfo -F signer "$mod" 2>/dev/null)
                if [[ -z "$signer" ]] || ! grep -Eq "$EAC2_WELL_KNOWN_KEYS" <<< "$signer"; then
                    external+=("$mod (${signer:-unsigned})")
                fi
                ;;
        esac
    done < /proc/modules

    if (( ${#unsigned[@]} )); then
        _eac2_fail "Signed kernel modules" "Unsigned modules loaded: ${unsigned[*]}." "$_eac2_attention_modules"
    elif (( ${#external[@]} )); then
        _eac2_fail "Signed kernel modules" "Modules signed by a non-well-known key: ${external[*]}. Remove the external DKMS/kmod drivers." "$_eac2_attention_modules"
    else
        _eac2_pass "Signed kernel modules" "All ${modules} loaded modules are signed."
    fi
}

eac2_check_handheld() {
    if eac2_is_handheld; then
        _eac2_fail "Supported device" \
            "This looks like a handheld device. Kernel lockdown can break TDP and fan controls on handhelds." \
            "$_eac2_attention_handheld"
        return
    fi
    _eac2_pass "Supported device"
}

eac2_check_flatpak_service() {
    if eac2_flatpak_service_installed; then
        _eac2_pass "EAC Flatpak helper service"
        return
    fi
    _eac2_fail "EAC Flatpak helper service" \
        "The EAC helper service is not installed.${EAC2_FLATPAK_SERVICE_ERROR:+ Last attempt: ${EAC2_FLATPAK_SERVICE_ERROR}.}" \
        "$_eac2_attention_flatpak"
}

# CachyOS validates its own EAC kernel, systemd-boot, Secure Boot database,
# TPM event log and kernel command line through eac-status. Reusing that tool
# keeps LinuxToys aligned with the distribution's procedure instead of
# re-deriving checks for its separate EAC boot entry.
eac2_check_cachyos_status() {
    local tool output status line label failed=0
    EAC2_CACHYOS_STATUS_READY=0

    # eac-status would only report downstream failures of an incomplete
    # setup, so surface the firmware step that has to happen first.
    if (( EAC2_CACHYOS_SETUP_BLOCKED )); then
        _eac2_fail "CachyOS EAC key enrollment" \
            "$EAC2_CACHYOS_SETUP_ERROR" \
            "CachyOS EAC key enrollment: $EAC2_CACHYOS_SETUP_ERROR"
        return
    fi

    if [[ -n "$EAC2_CACHYOS_SETUP_ERROR" ]]; then
        _eac2_warn "CachyOS EAC setup" "$EAC2_CACHYOS_SETUP_ERROR" "$EAC2_CACHYOS_SETUP_ERROR"
    fi

    if ! tool=$(_eac2_command eac-status); then
        _eac2_fail "CachyOS EAC status" \
            "eac-status is not installed. Update cachyos-settings, then run this script again." \
            "$_eac2_attention_cachyos_status"
        return
    fi

    output=$(sudo_ "$tool" 2>&1)
    status=$?

    while IFS= read -r line; do
        case "$line" in
            "[ OK ] "*)
                _eac2_pass "${line#\[ OK \] }"
                ;;
            "[FAIL] "*)
                label="${line#\[FAIL\] }"
                _eac2_fail "$label" "" "$label"
                failed=1
                ;;
            "[WARN] "*)
                label="${line#\[WARN\] }"
                _eac2_warn "$label" "" "$label"
                ;;
            "       "*)
                # eac-status follows a failed or warned check with indented
                # hints; keep them in the terminal log and the report dialog.
                label="${line#       }"
                printf '       %s\n' "$label"
                if (( ${#EAC2_ATTENTION[@]} )); then
                    EAC2_ATTENTION[-1]+=": $label"
                fi
                ;;
            "The boot files are ready."*)
                EAC2_CACHYOS_STATUS_READY=1
                ;;
            "Error: "*)
                _eac2_fail "CachyOS EAC status" "${line#Error: }" "$_eac2_attention_cachyos_status"
                failed=1
                ;;
        esac
    done <<< "$output"

    if (( status != 0 && ! failed )); then
        _eac2_fail "CachyOS EAC status" "eac-status exited with status $status." "$_eac2_attention_cachyos_status"
    fi

    if (( EAC2_CACHYOS_STATUS_READY )); then
        _eac2_pending "CachyOS EAC boot entry" \
            "The EAC boot files are ready. Boot the EAC entry with 'sudo eac-setup boot', then run this script again."
    fi
}

_eac2_pending_message() {
    local msg="" kernel_pending=0 arg
    if is_cachy; then
        printf '%s\n' "$_eac2_report_cachyos_pending"
        return
    fi
    if (( EAC2_UBLUE_KEY_PENDING )); then
        msg="$_eac2_report_ublue_key_pending"
    fi
    if (( EAC2_UBLUE_REBOOT_REQUIRED )); then
        [[ -n "$msg" ]] && msg+=$'\n\n'
        msg+="$_eac2_report_ublue_pending"
    fi
    for arg in "${EAC2_REQUIRED_ARGS[@]}"; do
        if ! eac2_live_has "$arg" && eac2_next_has "$arg"; then
            kernel_pending=1
            break
        fi
    done
    if (( kernel_pending )); then
        [[ -n "$msg" ]] && msg+=$'\n\n'
        msg+="$_eac2_report_pending"
    fi
    printf '%s\n' "${msg:-$_eac2_report_pending}"
}

eac2_assess() {
    EAC2_PASS=0
    EAC2_FAIL=0
    EAC2_SKIP=0
    EAC2_PENDING=0
    EAC2_ATTENTION=()

    printf '\nEasy Anti-Cheat 2 readiness check\n'
    printf 'Requirements: https://www.easy.ac/support/articles#linux-setup\n'
    if is_cachy; then
        printf 'CachyOS procedure: %s\n' "$EAC2_CACHYOS_WIKI_URL"
    fi
    printf '\n'

    eac2_check_handheld
    if eac2_is_handheld; then
        return
    fi

    eac2_check_flatpak_service
    if is_cachy; then
        eac2_check_cachyos_status
    else
        eac2_check_ublue_driver
        eac2_check_secure_boot
        eac2_check_mok
        eac2_check_tpm
        eac2_check_measured_boot
        eac2_check_iommu
        eac2_check_lockdown
        eac2_check_kexec
        eac2_check_bpf
        eac2_check_kernel_signature
        eac2_check_dkms
        eac2_check_modules
    fi

    printf '\n'
    if (( EAC2_FAIL )); then
        if is_cachy; then
            printf '%d of %d checks failed. Fix the items above, then run this script again.\n' \
                "$EAC2_FAIL" "$((EAC2_PASS + EAC2_FAIL + EAC2_SKIP + EAC2_PENDING))"
        else
            printf '%d of %d checks failed. Reboot after fixing the items above, then run this script again.\n' \
                "$EAC2_FAIL" "$((EAC2_PASS + EAC2_FAIL + EAC2_SKIP + EAC2_PENDING))"
        fi
    elif (( EAC2_PENDING )); then
        if is_cachy; then
            printf 'The CachyOS EAC boot entry is ready. Boot it with sudo eac-setup boot.\n'
        else
            printf '%s\n' "$(_eac2_pending_message)"
        fi
    elif (( EAC2_SKIP )); then
        printf 'All %d checks passed; %d could not be verified on this system.\n' \
            "$EAC2_PASS" "$EAC2_SKIP"
    else
        printf 'All %d checks passed. This system meets the EAC2 requirements.\n' \
            "$EAC2_PASS"
    fi
}

eac2_report() {
    local msg
    if eac2_is_handheld; then
        warn "$_eac2_report_handheld"
    elif (( EAC2_FAIL )); then
        msg="$_eac2_report_fail\n\n$(printf '%s\n' "${EAC2_ATTENTION[@]}")"
        (( EAC2_PENDING )) && msg+="\n\n$(_eac2_pending_message)"
        warn "$msg"
    elif (( ${#EAC2_ATTENTION[@]} )); then
        msg="$_eac2_report_warn\n\n$(printf '%s\n' "${EAC2_ATTENTION[@]}")"
        (( EAC2_PENDING )) && msg+="\n\n$(_eac2_pending_message)"
        warn "$msg"
    elif (( EAC2_PENDING )); then
        info "$(_eac2_pending_message)"
    elif (( EAC2_SKIP )); then
        info "$_eac2_report_skip"
    else
        info "$_eac2_report_success"
    fi
}

eac2_main() {
    eac2_require_untainted_kernel
    eac2_require_supported_bootloader
    askpass

    # CachyOS lets eac-setup build its own EAC boot entry from the running
    # command line; the generic kernel-argument collection does not apply.
    if ! is_cachy; then
        eac2_collect_next_args
        eac2_build_required_args
    fi

    if ! is_cachy && ! is_ostree; then
        eac2_install_verification_tools
    fi
    eac2_install_flatpak_service
    eac2_apply
    if ! is_cachy; then
        eac2_collect_next_args
    fi
    eac2_assess
    eac2_report
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    eac2_main "$@"
fi


bootloader_upd() {
    if ! is_ostree; then
        local exit_status
        if is_fedora || is_rhel; then
            sudo_ grub2-mkconfig -o /boot/grub2/grub.cfg || die "Unable to update bootloader"
            _append_transmap "updated bootloader"
        elif is_suse; then
            if command -v sdbootutil >/dev/null 2>&1 && sudo_ sdbootutil is-installed >/dev/null 2>&1; then
                sudo_ sdbootutil update-all-entries || die "Unable to update bootloader"
            else
                sudo_ grub2-mkconfig -o /boot/grub2/grub.cfg || die "Unable to update bootloader"
            fi
            _append_transmap "updated bootloader"
        elif is_arch || is_cachy; then
            if command -v limine-mkinitcpio >/dev/null 2>&1; then
                sudo_ limine-mkinitcpio || die "Unable to update bootloader"
            elif command -v sdboot-manage >/dev/null 2>&1 &&
                sudo_ bootctl is-installed >/dev/null 2>&1; then
                sudo_ sdboot-manage gen || die "Unable to update bootloader"
            elif command -v bootctl >/dev/null 2>&1 && sudo_ bootctl is-installed >/dev/null 2>&1; then
                # systemd-boot is what is actually installed in the ESP. Check it
                # before grub-mkconfig: the grub package can be present (and even
                # expose grub-mkconfig) on a system that boots with systemd-boot,
                # and running its tool then fails with "Unable to update
                # bootloader" for no good reason.
                #
                # Updating the systemd-boot EFI binary is also optional here: it
                # only refreshes the loader itself, not the kernel entries, and
                # older systemd versions exit non-zero when the installed binary
                # is already current ("same boot loader version in place
                # already"). Keep it graceful so a no-op update cannot abort the
                # operation.
                sudo_ bootctl update --graceful ||
                    echo "Could not update the systemd-boot EFI binary; continuing." >&2
            elif command -v grub-mkconfig >/dev/null 2>&1; then
                sudo_ grub-mkconfig -o /boot/grub/grub.cfg || die "Unable to update bootloader"
            else
                die "Unable to determine installed bootloader"
            fi
            _append_transmap "updated bootloader"
        elif is_ubuntu; then
            if command -v update-grub >/dev/null 2>&1; then
                sudo_ update-grub || fatal "Unable to update bootloader"
            elif command -v kernelstub >/dev/null 2>&1 && sudo_ bootctl is-installed >/dev/null 2>&1; then
                # GRUB-less systemd-boot installs like Pop!_OS manage entries
                # through kernelstub; a plain run regenerates them from its
                # configuration.
                sudo_ kernelstub || fatal "Unable to update bootloader"
            elif command -v bootctl >/dev/null 2>&1 && sudo_ bootctl is-installed >/dev/null 2>&1; then
                sudo_ bootctl update || fatal "Unable to update bootloader"
            else
                fatal "Unable to determine installed bootloader"
            fi
            _append_transmap "updated bootloader"
        elif is_debian; then
            {
                sudo_ update-grub && exit_status=0 || {
                    if sudo_ bootctl is-installed >/dev/null 2>&1; then
                        sudo_ bootctl update
                        exit_status=0
                    else
                        exit_status=1
                    fi
                }
            }
            [ "$exit_status" -eq 0 ] || fatal "Unable to update bootloader"
            _append_transmap "updated bootloader"
        elif is_solus; then
            { sudo_ clr-boot-manager update || sudo_ grub-mkconfig -o /boot/grub/grub.cfg; } || fatal "Unable to update bootloader"
            _append_transmap "updated bootloader"
        fi
    else
        return 0
    fi
}

initramfs_upd() {
    if is_debian || is_ubuntu; then
        sudo_ update-initramfs -u -k all || die "Failed to update initramfs"
    elif is_arch || is_cachy; then
        if command -v dracut &> /dev/null; then
            sudo_ dracut -f --regenerate-all || die "Failed to update dracut"
        else
            sudo_ mkinitcpio -P || die "Failed to update mkinitcpio"
        fi
    elif is_fedora || is_suse || is_rhel ; then
        sudo_ dracut -f --regenerate-all || die "Failed to update dracut"
    fi
    _append_transmap "updated initramfs"
}

kargs_upd() {
    for arg in "$@"; do
        sudo_ rpm-ostree kargs --append="$arg" || fatal "Failed to update rpm-ostree kargs"
        _append_transmap "updated kargs $arg"
    done
}

# Idempotent rpm-ostree variants: --append-if-missing/--delete-if-present keep
# repeated script runs from stacking duplicate arguments or leaving conflict
# arguments in the pending deployment.
kargs_add() {
    local _args=()
    for arg in "$@"; do
        _args+=("--append-if-missing=$arg")
    done
    (( ${#_args[@]} )) || return 0
    sudo_ rpm-ostree kargs "${_args[@]}" || fatal "Failed to update rpm-ostree kargs"
    _append_transmap "added kargs $*"
}

kargs_rm() {
    local _args=()
    for arg in "$@"; do
        _args+=("--delete-if-present=$arg")
    done
    (( ${#_args[@]} )) || return 0
    sudo_ rpm-ostree kargs "${_args[@]}" || fatal "Failed to update rpm-ostree kargs"
    _append_transmap "removed kargs $*"
}

grubbyargs_upd () {
    if ! which grubby &> /dev/null; then
        pkg_install grubby
    fi
    for arg in "$@"; do
        sudo_ grubby --args="$arg" --update-kernel ALL || fatal "Failed to update grubby kargs"
        _append_transmap "updated grubby kargs $arg"
    done
}

grubbyargs_rm () {
    if ! which grubby &> /dev/null; then
        pkg_install grubby
    fi
    (( $# )) || return 0
    sudo_ grubby --remove-args="$*" --update-kernel ALL || fatal "Failed to update grubby kargs"
    _append_transmap "removed grubby kargs $*"
}

# Kernel parameters on kernelstub-managed systemd-boot installs (Pop!_OS):
# boot entries are generated from kernelstub's own configuration, which never
# reads /etc/kernel/cmdline.d, so parameters must go through kernelstub itself.
# Returns 1 on systems kernelstub does not manage (callers fall back to the
# cmdline.d/GRUB drop-ins). Applied options are idempotent, so a rerun after a
# partial failure does not duplicate them.
kernelstubargs_upd() {
    command -v kernelstub >/dev/null 2>&1 || return 1
    sudo_ bootctl is-installed >/dev/null 2>&1 || return 1
    sudo_ kernelstub -a "$*" || fatal "Failed to update kernel args"
    _append_transmap "updated kernelstub kargs $*"
}

# Signing is useful when Secure Boot is enforced or the firmware is in
# UEFI Setup Mode (preparing for Secure Boot provisioning).
secureboot_signing_applicable() {
    local state
    [[ -d /sys/firmware/efi ]] || return 1
    command -v mokutil >/dev/null 2>&1 || return 1
    state=$(LC_ALL=C mokutil --sb-state 2>/dev/null) || return 1
    [[ "$state" == *"SecureBoot enabled"* ]] ||
        [[ "$state" == *"Platform is in Setup Mode"* ]]
}

secureboot_check() {
    local _ubuntumok=0
    for arg in "$@"; do
        if [[ "$arg" == "--ubuntumok" ]]; then
            _ubuntumok=1
        fi
    done
    secureboot_signing_applicable || return 0
    if is_fedora || is_rhel || is_ostree; then
        call_script modsign
    elif is_ubuntu; then
        if [ "$ID" = "pop" ]; then
            pkg_install shim-signed
        fi
        { sudo_ mokutil --test-key /var/lib/shim-signed/mok/MOK.der | grep -q "not enrolled" && \
            { sudo_ update-secureboot-policy --enroll-key || die "Failed to update secure boot policy"; }; } || true
    elif is_debian; then
        if [ "$_ubuntumok" -eq 1 ] && [ ! -f /var/lib/shim-signed/mok/MOK.der ]; then
            prep_dir /var/lib/shim-signed/mok/
            openssl req -nodes -new -x509 -newkey rsa:2048 -keyout MOK.priv -outform DER -out MOK.der -days 36500 -subj "/CN=LinuxToys/"
            openssl x509 -inform der -in MOK.der -out MOK.pem
            sudo_ mokutil --import /var/lib/shim-signed/mok/MOK.der || die "Failed to create ubuntu-like key"
        else
            { sudo_ mokutil --test-key /var/lib/dkms/mok.pub | grep -q "not enrolled" && \
                { sudo_ mokutil --import /var/lib/dkms/mok.pub || die "Failed to update secure boot policy"; }; } || true
        fi
    fi
}

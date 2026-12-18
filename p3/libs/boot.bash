
# GRUB helpers save the caller's working directory and chdir back after probing
# devices. When a script inherits a cwd the elevated user cannot traverse (for
# example the FUSE mount of an AppImage or a user-only home), grub-probe aborts
# with "cannot restore the original directory" and the bootloader update fails.
# Run bootloader commands from / so that restore always succeeds.
_bootloader_run() {
    ( cd / && "$@" )
}

bootloader_upd() {
    if ! is_ostree; then
        local exit_status
        if is_fedora || is_rhel; then
            _bootloader_run sudo_ grub2-mkconfig -o /boot/grub2/grub.cfg || die "Unable to update bootloader"
            _append_transmap "updated bootloader"
        elif is_suse; then
            if command -v sdbootutil >/dev/null 2>&1 && sudo_ sdbootutil is-installed >/dev/null 2>&1; then
                _bootloader_run sudo_ sdbootutil update-all-entries || die "Unable to update bootloader"
            else
                _bootloader_run sudo_ grub2-mkconfig -o /boot/grub2/grub.cfg || die "Unable to update bootloader"
            fi
            _append_transmap "updated bootloader"
        elif is_arch || is_cachy; then
            if command -v limine-mkinitcpio >/dev/null 2>&1; then
                _bootloader_run sudo_ limine-mkinitcpio || die "Unable to update bootloader"
            elif command -v sdboot-manage >/dev/null 2>&1 &&
                sudo_ bootctl is-installed >/dev/null 2>&1; then
                _bootloader_run sudo_ sdboot-manage gen || die "Unable to update bootloader"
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
                _bootloader_run sudo_ bootctl update --graceful ||
                    echo "Could not update the systemd-boot EFI binary; continuing." >&2
            elif command -v grub-mkconfig >/dev/null 2>&1; then
                _bootloader_run sudo_ grub-mkconfig -o /boot/grub/grub.cfg || die "Unable to update bootloader"
            else
                die "Unable to determine installed bootloader"
            fi
            _append_transmap "updated bootloader"
        elif is_ubuntu; then
            if command -v update-grub >/dev/null 2>&1; then
                _bootloader_run sudo_ update-grub || fatal "Unable to update bootloader"
            elif command -v kernelstub >/dev/null 2>&1 && sudo_ bootctl is-installed >/dev/null 2>&1; then
                # GRUB-less systemd-boot installs like Pop!_OS manage entries
                # through kernelstub; a plain run regenerates them from its
                # configuration.
                _bootloader_run sudo_ kernelstub || fatal "Unable to update bootloader"
            elif command -v bootctl >/dev/null 2>&1 && sudo_ bootctl is-installed >/dev/null 2>&1; then
                _bootloader_run sudo_ bootctl update || fatal "Unable to update bootloader"
            else
                fatal "Unable to determine installed bootloader"
            fi
            _append_transmap "updated bootloader"
        elif is_debian; then
            {
                _bootloader_run sudo_ update-grub && exit_status=0 || {
                    if sudo_ bootctl is-installed >/dev/null 2>&1; then
                        _bootloader_run sudo_ bootctl update
                        exit_status=0
                    else
                        exit_status=1
                    fi
                }
            }
            [ "$exit_status" -eq 0 ] || fatal "Unable to update bootloader"
            _append_transmap "updated bootloader"
        elif is_solus; then
            { _bootloader_run sudo_ clr-boot-manager update || _bootloader_run sudo_ grub-mkconfig -o /boot/grub/grub.cfg; } || fatal "Unable to update bootloader"
            _append_transmap "updated bootloader"
        fi
    else
        return 0
    fi
}

initramfs_upd() {
    if is_debian || is_ubuntu; then
        sudo_ update-initramfs -u -k all || die "Failed to update initramfs"
    elif is_manjaro; then
        if command -v dracut &> /dev/null; then
            sudo_ dracut -f --regenerate-all || die "Failed to update dracut"
        elif compgen -G "/etc/mkinitcpio.d/*.preset" > /dev/null; then
            sudo_ mkinitcpio -P || die "Failed to update mkinitcpio"
        else
            warn "No mkinitcpio presets found in /etc/mkinitcpio.d; skipping initramfs update"
            return 0
        fi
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

# Generate the Ubuntu-compatible key pair used by the explicit Debian
# --ubuntumok route. Prefer the distro's own policy tool so the result follows
# Ubuntu's default subject and permissions; Debian's tool has no --new-key, so
# that path falls back to a local pair.
secureboot_mok_generate() {
    local mokdir=/var/lib/shim-signed/mok
    local mokkey="$mokdir/MOK.priv"
    local mokcert="$mokdir/MOK.der"
    prep_dir "$mokdir/"
    if command -v update-secureboot-policy >/dev/null 2>&1; then
        sudo_ env SHIM_NOTRIGGER=y update-secureboot-policy --new-key || true
    fi
    if [ -f "$mokcert" ] && [ -f "$mokkey" ]; then
        return 0
    fi
    sudo_ openssl req -nodes -new -x509 -newkey rsa:2048 \
        -keyout "$mokkey" -outform DER -out "$mokcert" \
        -days 36500 -subj "/CN=LinuxToys/" || return 1
    sudo_ chmod 600 "$mokkey"
    sudo_ chmod 644 "$mokcert"
    sudo_ openssl x509 -inform der -in "$mokcert" -out "$mokdir/MOK.pem" || return 1
    sudo_ chmod 644 "$mokdir/MOK.pem"
}

# Enroll an Ubuntu-style MOK unless it is already enrolled or already waiting
# for the next boot's enrollment prompt.
secureboot_mok_enroll() {
    local mokcert="$1"
    local state
    state=$(LC_ALL=C sudo_ mokutil --test-key "$mokcert" 2>/dev/null || true)
    case "$state" in
        *"is already enrolled"*|*"is already in the enrollment request"*) return 0 ;;
    esac
    if command -v update-secureboot-policy >/dev/null 2>&1; then
        sudo_ update-secureboot-policy --enroll-key || die "Failed to update secure boot policy"
    else
        sudo_ mokutil --import "$mokcert" || die "Failed to import secure boot key"
    fi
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
        local mokcert=/var/lib/shim-signed/mok/MOK.der
        if [ "$ID" = "pop" ]; then
            pkg_install shim-signed
        fi
        # Ubuntu's DKMS/shim machinery generates this key when a third-party
        # module needs it. Minting a LinuxToys key here would add a MOK that
        # does not match the distro signing chain and that EAC2 rejects, so
        # only enroll the key the distribution actually produced.
        [ -f "$mokcert" ] || return 0
        secureboot_mok_enroll "$mokcert"
    elif is_debian; then
        if [ "$_ubuntumok" -eq 1 ] && [ ! -f /var/lib/shim-signed/mok/MOK.der ]; then
            secureboot_mok_generate || die "Failed to create ubuntu-like key"
            sudo_ mokutil --import /var/lib/shim-signed/mok/MOK.der || die "Failed to create ubuntu-like key"
        elif [ -f /var/lib/dkms/mok.pub ]; then
            { sudo_ mokutil --test-key /var/lib/dkms/mok.pub 2>/dev/null | grep -q "not enrolled" && \
                { sudo_ mokutil --import /var/lib/dkms/mok.pub || die "Failed to update secure boot policy"; }; } || true
        fi
    fi
}

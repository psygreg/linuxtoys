#!/usr/bin/env bash
# name: biometry_setup
# version: 1.0
# description: biometry_setup_desc
# icon: biometry.svg
# compat: ubuntu, debian, fedora, rhel, arch, cachy, manjaro, suse, solus, ostree, ublue, gregos
# nocontainer
# revert: no

# --- Start of the script code ---
# Exit contract: 0 = fingerprint enrolled and verified; 100 = cancelled or a
# retryable enrollment/verification/PAM failure (no auto-revert); 1 = the
# fingerprint device is not compatible with fprintd (auto-revert).
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_

# Dialog strings live in libs/lang/<code>.lib. The inline English floors keep
# the script legible when a synced language file predates these keys.
: "${_biometry_title:=Biometry Setup}"
: "${_biometry_no_device:=No fingerprint reader compatible with fprintd was found. Make sure the device is connected and supported by libfprint, then try again.}"
: "${_biometry_pam_failed:=Fingerprint authentication could not be enabled in the PAM configuration. Fingerprints were not changed.}"
: "${_biometry_finger_prompt:=Select the finger to enroll. Fingers that are already enrolled will be verified instead.}"
: "${_biometry_finger_right_thumb:=Right thumb}"
: "${_biometry_finger_right_index:=Right index finger}"
: "${_biometry_finger_right_middle:=Right middle finger}"
: "${_biometry_finger_right_ring:=Right ring finger}"
: "${_biometry_finger_right_little:=Right little finger}"
: "${_biometry_finger_left_thumb:=Left thumb}"
: "${_biometry_finger_left_index:=Left index finger}"
: "${_biometry_finger_left_middle:=Left middle finger}"
: "${_biometry_finger_left_ring:=Left ring finger}"
: "${_biometry_finger_left_little:=Left little finger}"
: "${_biometry_enrolled_suffix:= (already enrolled)}"
: "${_biometry_enroll_help:=You will now be asked to touch the fingerprint sensor several times. Keep your finger on the sensor until enrollment completes.}"
: "${_biometry_enroll_failed:=Fingerprint enrollment did not complete. Run this feature again to retry or enroll another finger.}"
: "${_biometry_verify_help:=Touch the fingerprint sensor to verify the enrolled finger.}"
: "${_biometry_verify_failed:=Fingerprint verification failed. Run this feature again to retry or enroll another finger.}"
: "${_biometry_success:=Fingerprint enrolled and verified successfully.}"
: "${cancelmsg:=Cancel}"
: "${incompatmsg:=Your operating system is not compatible.}"

_biometry_user="${SUDO_USER:-$(id -un)}"

# Resolve a host tool even when the desktop user's PATH omits sbin directories
# (pam-auth-update and pam-config live under /usr/sbin on some distributions).
_biometry_bin() {
    local name=$1 path
    for path in "/usr/sbin/$name" "/sbin/$name" "/usr/bin/$name" "/bin/$name"; do
        if [ -x "$path" ]; then
            printf '%s\n' "$path"
            return 0
        fi
    done
    if path=$(command -v "$name" 2>/dev/null); then
        printf '%s\n' "$path"
        return 0
    fi
    return 1
}

# Return the first fingerprint device exposed by fprintd. The D-Bus call is
# language-independent, unlike parsing fprintd-list's human-readable output.
_biometry_device() {
    local output="" device=""
    if command -v busctl >/dev/null 2>&1; then
        output=$(busctl --system call net.reactivated.Fprint \
            /net/reactivated/Fprint/Manager \
            net.reactivated.Fprint.Manager GetDevices 2>/dev/null) || output=""
        device=$(grep -o '"/net/reactivated/Fprint/Device/[0-9]*"' <<< "$output" |
            head -n 1 | tr -d '"' || true)
        if [ -n "$device" ]; then
            printf '%s\n' "$device"
            return 0
        fi
    fi
    # Older fprintd builds or a broken busctl call: fall back to the CLI.
    fprintd-list "$_biometry_user" 2>/dev/null |
        sed -n 's#^Device at \(/net/reactivated/Fprint/Device/[0-9]*\)$#\1#p' |
        head -n 1 || true
    return 0
}

# List the fingers already enrolled for the current user. fprintd-list is the
# stable CLI entry point and prints the canonical finger identifiers verbatim.
_biometry_enrolled() {
    fprintd-list "$_biometry_user" 2>/dev/null |
        grep -oE '(left|right)-(thumb|index-finger|middle-finger|ring-finger|little-finger)' |
        sort -u || true
}

# Add pam_fprintd.so to an Arch-style system-auth stack. The line goes after the
# faillock preauth check so locked accounts are still rejected, and before the
# regular password modules so a successful scan skips the password prompt.
_biometry_pam_file() {
    local pam_file=$1 tmp
    [ -f "$pam_file" ] || return 1
    if grep -q 'pam_fprintd\.so' "$pam_file"; then
        return 0
    fi

    prep_edit "$pam_file"
    tmp=$(mktemp) || return 1
    if grep -q 'pam_faillock\.so[[:space:]]\+preauth' "$pam_file"; then
        awk '
            /pam_faillock\.so[[:space:]]+preauth/ && !added {
                print
                print "auth sufficient pam_fprintd.so"
                added = 1
                next
            }
            { print }
        ' "$pam_file" > "$tmp" || {
            rm -f "$tmp"
            return 1
        }
    else
        {
            printf '#%%PAM-1.0\n'
            printf 'auth sufficient pam_fprintd.so\n'
            grep -v '^#%PAM-1.0$' "$pam_file" || true
        } > "$tmp" || {
            rm -f "$tmp"
            return 1
        }
    fi
    sudo_ install -m 0644 "$tmp" "$pam_file" || {
        rm -f "$tmp"
        return 1
    }
    rm -f "$tmp"
}

_biometry_pam_solus() {
    local pam_file=/etc/pam.d/system-auth
    if [ ! -f "$pam_file" ] && [ -f /usr/share/defaults/etc/pam.d/system-auth ]; then
        sudo_ install -D -m 0644 /usr/share/defaults/etc/pam.d/system-auth "$pam_file" || return 1
        _append_transmap "created $pam_file"
    fi
    _biometry_pam_file "$pam_file"
}

_biometry_configure_pam() {
    local tool
    if is_ubuntu || is_debian; then
        tool=$(_biometry_bin pam-auth-update) || return 1
        sudo_ env DEBIAN_FRONTEND=noninteractive "$tool" --enable fprintd
    elif is_fedora || is_rhel || is_ostree; then
        tool=$(_biometry_bin authselect) || return 1
        if ! "$tool" current >/dev/null 2>&1; then
            sudo_ "$tool" select local --force || return 1
        fi
        if ! "$tool" current 2>/dev/null | grep -q 'with-fingerprint'; then
            sudo_ "$tool" enable-feature with-fingerprint || return 1
        fi
        sudo_ "$tool" apply-changes
    elif is_arch || is_cachy || is_manjaro; then
        _biometry_pam_file /etc/pam.d/system-auth
    elif is_suse; then
        tool=$(_biometry_bin pam-config) || return 1
        sudo_ "$tool" --update --fprintd || sudo_ "$tool" --add --fprintd
    elif is_solus; then
        _biometry_pam_solus
    else
        return 1
    fi
}

_biometry_install() {
    if is_ubuntu || is_debian; then
        pkg_install fprintd libpam-fprintd
    elif is_fedora || is_rhel; then
        pkg_install fprintd fprintd-pam
    elif is_ostree; then
        # rpm-ostree parks the packages in a pending deployment; exit 100 makes
        # the user reboot and rerun instead of treating it as a failed setup.
        pkg_install --ostreecheck fprintd fprintd-pam
    elif is_arch || is_cachy || is_manjaro; then
        pkg_install fprintd
    elif is_suse; then
        pkg_install fprintd fprintd-pam
    elif is_solus; then
        pkg_install fprintd
    else
        die "$incompatmsg"
    fi
}

# GregOS already ships fprintd, the PAM module and the authselect feature, so it
# goes straight to enrollment.
if ! is_gregos; then
    sudo_rq
    _biometry_install
    sudo_ systemctl start fprintd >/dev/null 2>&1 || true
fi

_biometry_dev=$(_biometry_device)
if [ -z "$_biometry_dev" ]; then
    die "$_biometry_no_device"
fi

if ! is_gregos; then
    if ! _biometry_configure_pam; then
        warn "$_biometry_pam_failed"
        exit 100
    fi
fi

_biometry_fingers=(
    right-thumb
    right-index-finger
    right-middle-finger
    right-ring-finger
    right-little-finger
    left-thumb
    left-index-finger
    left-middle-finger
    left-ring-finger
    left-little-finger
)
_biometry_labels=(
    "$_biometry_finger_right_thumb"
    "$_biometry_finger_right_index"
    "$_biometry_finger_right_middle"
    "$_biometry_finger_right_ring"
    "$_biometry_finger_right_little"
    "$_biometry_finger_left_thumb"
    "$_biometry_finger_left_index"
    "$_biometry_finger_left_middle"
    "$_biometry_finger_left_ring"
    "$_biometry_finger_left_little"
)

_biometry_enrolled_fingers=$(_biometry_enrolled)
_biometry_options=()
for _biometry_i in "${!_biometry_fingers[@]}"; do
    if grep -qx "${_biometry_fingers[$_biometry_i]}" <<< "$_biometry_enrolled_fingers"; then
        _biometry_options+=("${_biometry_labels[$_biometry_i]}${_biometry_enrolled_suffix}")
    else
        _biometry_options+=("${_biometry_labels[$_biometry_i]}")
    fi
done
_biometry_options+=("$cancelmsg")

_biometry_choice=$(radioselect --no-default \
    --title "$_biometry_title" \
    --text "$_biometry_finger_prompt" \
    "${_biometry_options[@]}") || exit 100

_biometry_finger=""
_biometry_existing=0
for _biometry_i in "${!_biometry_options[@]}"; do
    if [ "${_biometry_options[$_biometry_i]}" = "$_biometry_choice" ]; then
        _biometry_finger="${_biometry_fingers[$_biometry_i]}"
        if grep -qx "$_biometry_finger" <<< "$_biometry_enrolled_fingers"; then
            _biometry_existing=1
        fi
        break
    fi
done
if [ -z "$_biometry_finger" ]; then
    exit 100
fi

if [ "$_biometry_existing" -eq 0 ]; then
    zeninf "$_biometry_enroll_help"
    if ! fprintd-enroll -f "$_biometry_finger" "$_biometry_user"; then
        warn "$_biometry_enroll_failed"
        exit 100
    fi
fi

zeninf "$_biometry_verify_help"
if ! fprintd-verify -f "$_biometry_finger" "$_biometry_user"; then
    warn "$_biometry_verify_failed"
    exit 100
fi

zeninf "$_biometry_success"

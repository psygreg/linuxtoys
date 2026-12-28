# --- Package Management ---

# Consumed by the standalone installer after sourcing this file.
# shellcheck disable=SC2034
LINUXTOYS_PACKAGE_GUARD_API=2

# Guards against pacman and apt database locks

# Localized strings for the guards, read from the same translation store the
# GUI uses (libs/lang/<code>.json) so dialogs emitted while a package script
# runs match the app's chosen language. Selection mirrors
# lang_utils.detect_system_language(): the saved preference in
# ~/.config/linuxtoys/language.conf wins, then $LANG[:2] (with nn→nb), and a
# language only counts when its file exists; English is the floor.
#
# jq is the JSON reader (a runtime dependency of the app builds). One jq pass
# merges the chosen language over en.json, so a language that has not
# translated a newer key yet inherits the English line instead of an empty
# dialog; keys resolving to nothing are skipped so the inline literals below
# survive — those are also what every fallback degrades to (jq missing, JSON
# unreadable, no lang tree), because a guard must never print an empty line.
#
# The same store carries the native-route refusal lines (pkg_flat,
# pkg_flat_extension, pkg_appimage) that the ARM64 ISA gates and the Flatpak
# preflights emit through die(); they are loaded here so the refusals speak
# the user's language too.
#
# '@{key}' references are resolved by the Python side only; the guard strings
# carry none. The '${manager}' splice follows the file's own '${version}'
# placeholder convention and is filled by _pkg_guard_fmt at print time.
_pkg_guard_fmt () {
    printf '%s' "${1//\$\{manager\}/$2}"
}

# Ensure an apt recovery failure message carried into die()/the dialog includes
# the concrete terminal commands a user needs. The English guard keys carry
# them already; older translations gain the English command block instead of a
# dead-end sentence.
_pkg_guard_apt_failure () {
    local _message="$1"
    if [[ "$_message" != *"dpkg --configure -a"* ]]; then
        _message+=$'\n\n'"$PKG_GUARD_APT_MANUAL_FIX"
    fi
    printf '%s' "$_message"
}

# Recognize pacman repository database signature failures, where a mirror
# served an outdated/corrupt database or the local keyring needs refreshing.
_pkg_signature_invalid () {
    grep -Eqi 'signature from .* is invalid|invalid signature' "$1" 2>/dev/null
}

_pkg_guard_l10n () {
    [[ -n "${_PKG_GUARD_L10N_DONE:-}" ]] && return 0
    _PKG_GUARD_L10N_DONE=1

    local _langdir="$SCRIPT_DIR/libs/lang"
    [[ -f "$_langdir/en.json" ]] || return 0
    command -v jq >/dev/null 2>&1 || return 0

    local _code=""
    local _cfg="$HOME/.config/linuxtoys/language.conf"
    if [[ -f "$_cfg" ]]; then
        _code=$(sed -n 's/^[[:space:]]*code[[:space:]]*=[[:space:]]*\([A-Za-z0-9_]*\).*$/\1/p' "$_cfg" | tail -n 1) || _code=""
    fi
    if [[ -z "$_code" || ! -f "$_langdir/$_code.json" ]]; then
        _code="${LANG:0:2}"
        [[ "$_code" == "nn" ]] && _code="nb"
        [[ -f "$_langdir/$_code.json" ]] || _code="en"
    fi

    local _pairs
    _pairs=$(jq -r -sr '
        (.[1] * .[0]) as $t |
        [
            ["PKG_GUARD_WAIT_NAMED", "pkg_guard_wait_named"],
            ["PKG_GUARD_WAIT", "pkg_guard_wait"],
            ["PKG_GUARD_TIMEOUT_NAMED", "pkg_guard_timeout_named"],
            ["PKG_GUARD_TIMEOUT", "pkg_guard_timeout"],
            ["PKG_GUARD_AUDIT", "pkg_guard_audit"],
            ["PKG_GUARD_BROKEN", "pkg_guard_broken"],
            ["PKG_GUARD_AUDIT_FAIL", "pkg_guard_audit_fail"],
            ["PKG_GUARD_BROKEN_FAIL", "pkg_guard_broken_fail"],
            ["PKG_GUARD_BROKEN_PENDING", "pkg_guard_broken_pending"],
            ["PKG_GUARD_CACHYOS_SIGNATURE_FAIL", "pkg_guard_cachyos_signature_fail"],
            ["PKG_FLAT_INVALID_SCOPE", "pkg_flat_invalid_scope"],
            ["PKG_FLAT_ARG_REQUIRES_VALUE", "pkg_flat_arg_requires_value"],
            ["PKG_FLAT_SETUP_REQUIRED", "pkg_flat_setup_required"],
            ["PKG_FLAT_PREFLIGHT_FAILED", "pkg_flat_preflight_failed"],
            ["PKG_FLAT_NO_REFS", "pkg_flat_no_refs"],
            ["PKG_EXT_USAGE", "pkg_ext_usage"],
            ["PKG_EXT_UNAVAILABLE", "pkg_ext_unavailable"],
            ["PKG_EXT_NO_REFS", "pkg_ext_no_refs"],
            ["PKG_EXT_INVALID_PLAN", "pkg_ext_invalid_plan"],
            ["PKG_EXT_SKIPPED", "pkg_ext_skipped"],
            ["PKG_APPIMAGE_NO_FUSE_CANDIDATE", "pkg_appimage_no_fuse_candidate"]
        ] as $m |
        $m[]
        | (.[0] as $var | ($t[.[1]]) as $v
          | if ($v | type) == "string" and ($v | length) > 0
            then ($var + "=" + ($v | @sh))
            else empty end)
    ' "$_langdir/$_code.json" "$_langdir/en.json") || return 0
    eval "$_pairs" || return 0
    return 0
}

# Inline English floor: used verbatim when jq or the language files are
# unavailable, and the base any empty/untranslated key keeps. Single-quoted:
# these strings carry the literal '${manager}' placeholder, which double
# quotes would expand away when unbound at assignment time.
PKG_GUARD_WAIT_NAMED='Another package operation is in progress (${manager}). Waiting for it to finish...'
PKG_GUARD_WAIT='Another package operation is in progress. Waiting for it to finish...'
PKG_GUARD_TIMEOUT_NAMED='Another package operation (${manager}) is still running and is taking too long. Please wait for it to finish, then try again.'
PKG_GUARD_TIMEOUT='Another package operation is still running and is taking too long. Please wait for the ongoing operation to finish, then try again.'
PKG_GUARD_AUDIT='An interrupted package operation was detected. Attempting recovery...'
PKG_GUARD_BROKEN='Broken package dependencies were detected. Attempting recovery...'
PKG_GUARD_AUDIT_FAIL='Automatic recovery of the interrupted package operation failed. Manual intervention is required.

Close other package managers, open a terminal, and run:

    sudo dpkg --configure -a
    sudo apt-get --fix-broken install

Then try again. If these commands report errors, resolve them before retrying.'
PKG_GUARD_BROKEN_FAIL='Could not repair the broken package dependencies automatically. Manual intervention is required.

Close other package managers, open a terminal, and run:

    sudo dpkg --configure -a
    sudo apt-get --fix-broken install

Then try again. If these commands report errors, resolve them before retrying.'
PKG_GUARD_BROKEN_PENDING='Broken package dependencies remain after the automatic repair attempt. Manual intervention is required.

Close other package managers, open a terminal, and run:

    sudo dpkg --configure -a
    sudo apt-get --fix-broken install

Then try again. If these commands report errors, resolve them before retrying.'
PKG_GUARD_CACHYOS_SIGNATURE_FAIL='CachyOS package database signature verification failed. This usually means a mirror served an outdated database or the keyring needs refreshing. Manual intervention is required.

Close other package managers, open a terminal, and run:

    sudo cachyos-rate-mirrors
    sudo pacman -Syy

If the error persists, refresh the keyring and clear the cached databases:

    sudo pacman-key --populate archlinux cachyos
    sudo pacman-key --refresh-keys
    sudo rm -f /var/lib/pacman/sync/*.db*
    sudo pacman -Syy

CachyOS package database signature is invalid. Run "sudo cachyos-rate-mirrors && sudo pacman -Syy" in a terminal, then try again.'

PKG_GUARD_APT_MANUAL_FIX='Close other package managers, open a terminal, and run:

    sudo dpkg --configure -a
    sudo apt-get --fix-broken install

Then try again. If these commands report errors, resolve them before retrying.'

# Native-route refusal lines (ARM64 ISA gates and Flatpak preflights).
PKG_FLAT_INVALID_SCOPE='Invalid Flatpak scope'
PKG_FLAT_ARG_REQUIRES_VALUE='pkg_flat --remote/--scope requires a value'
PKG_FLAT_SETUP_REQUIRED='Configure Flatpak and its native remote before installing applications'
PKG_FLAT_PREFLIGHT_FAILED='Flatpak architecture/availability preflight failed'
PKG_FLAT_NO_REFS='No native Flatpak refs resolved'
PKG_EXT_USAGE='Usage: pkg_flat_extension APP_ID EXTENSION_ID'
PKG_EXT_UNAVAILABLE='Native extension unavailable for the installed application runtime'
PKG_EXT_NO_REFS='No native extension refs resolved'
PKG_EXT_INVALID_PLAN='Invalid native extension plan'
PKG_EXT_SKIPPED='Flatpak overlay skipped: no installed Flatpak application or runtime provides it'
PKG_APPIMAGE_NO_FUSE_CANDIDATE='No native FUSE 2 candidate is available; configure a supported repository before installing this AppImage'

# Strings load once at library source time; every return path of the loader is
# guarded, so a broken environment cannot abort the run under set -e.
_pkg_guard_l10n

# The core library defines the polkit-backed sudo shim runner after sourcing
# this module. A direct source (generated helper scripts for Homebrew) never
# reaches the paru/pamac paths, but keep the helper defined anyway.
if ! declare -F _lt_priv_with_shim >/dev/null 2>&1; then
    _lt_priv_with_shim() { "$@"; }
fi

# File-descriptor link lines under /proc, used by both manager lock scans.
# The scan is elevated only when cached sudo credentials or a live polkit
# broker make it free: `sudo -n` never prompts and succeeds only with an
# already-held authorization — which every guard call site has, because the
# pkg_* helpers authenticate (askpass) and sysup elevates (sudo_rq) before
# their guards run, and the updater service runs as root outright. Root-owned
# holders — packagekitd, unattended-upgr, pacman, pamac-daemon — are invisible
# to an unprivileged scan, which would misread a live lock as a stale one;
# with no authorization available the plain scan keeps package_guard's
# best-effort behavior.
_proc_fd_links () {
    # `find || true`: /proc vanishes PIDs under the scan on busy systems and
    # find reports that as a nonzero exit even with the errors silenced; the
    # scan exists to feed grep on the next pipe stage only, and its own status
    # must not abort generated bodies that run under set -o pipefail.
    if [ "$(id -u)" -eq 0 ]; then
        find /proc/[0-9]*/fd -maxdepth 1 -type l -printf '%l\n' 2>/dev/null || true
        return 0
    fi
    if sudo -n true >/dev/null 2>&1; then
        sudo -n find /proc/[0-9]*/fd -maxdepth 1 -type l -printf '%l\n' 2>/dev/null || true
        return 0
    fi
    find /proc/[0-9]*/fd -maxdepth 1 -type l -printf '%l\n' 2>/dev/null || true
    return 0
}

# Whether the pacman database lock is verifiably held open by a live process
# right now (the bash-side equivalent of package_guard._lock_actively_held).
# Presence also blocks transactions: libalpm can close its lock descriptor.
# An absent descriptor is never permission to unlink the database lock.
_pacman_lock_actively_held () {
    _proc_fd_links |
        grep -Eq '^/var/lib/pacman/db\.lck( \(deleted\))?$'
}

# Echo the name of the pacman-family manager currently busy, else fail (empty
# output). Mirrors package_guard.busy_native_manager_process() for the arch
# family: transaction tools (pacman and the AUR helpers that drive it) are
# proof of a transaction on their own, while the resident pamac-daemon only
# counts when it plausibly holds the package lock — otherwise the permanent
# daemon on pamac-installed systems would mark every install busy. Holders
# are not always visible (an unprivileged scan cannot read root descriptors
# and cached sudo tickets may be absent), so a daemon plus an existing lock
# file counts as busy: failing toward waiting beats the alternative of
# declaring a lock stale that a live transaction is holding.
_pacman_busy_manager () {
    local _name
    for _name in pacman paru pamac yay; do
        if pgrep -x "$_name" >/dev/null 2>&1; then
            echo "$_name"
            return 0
        fi
    done
    if pgrep -x pamac-daemon >/dev/null 2>&1 && [ -e /var/lib/pacman/db.lck ]; then
        echo "pamac-daemon"
        return 0
    fi
    return 1
}

# Seconds to wait for a busy pacman-family manager before giving up, mirroring
# package_guard.BUSY_WAIT_TIMEOUT_SECONDS so both layers behave alike.
PACMAN_BUSY_WAIT_TIMEOUT=300

# Bounded wait for the native package manager to go idle. The dispatch-time
# preflight in package_guard runs only once: a manager starting afterward —
# after the sudo prompt, a mirror sync, a background queue job — still holds
# the alpm database lock in every transaction below, so it must be waited for
# here as well, not collided with.
pacman_busy_wait () {
    _pkg_wait_until_idle pacman "$((SECONDS + PACMAN_BUSY_WAIT_TIMEOUT))" ||
        die "$PKG_GUARD_TIMEOUT"
}

# Bounded standby for the database lock file itself, mirroring the runners'
# standby-then-timeout posture (package_guard.wait_for_idle): wait out a
# verifiable live holder — including the ones the recognized manager list
# cannot name (an AUR helper or another libalpm client) — so the usual
# collision resolves on its own and only an operation that is STILL running
# after the shared timeout stops the run.
pacman_lock_standby () {
    _pkg_wait_until_idle pacman "$((SECONDS + PACMAN_BUSY_WAIT_TIMEOUT))"
}

pacman_lock_guard () {
    # libalpm can close its descriptor while retaining db.lck. Neither a
    # missing PID nor an empty fd scan proves that unlinking it is safe.
    # Wait boundedly, then require manual recovery; never remove native locks.
    _pkg_wait_until_idle pacman "$((SECONDS + PACMAN_BUSY_WAIT_TIMEOUT))" ||
        die "$PKG_GUARD_TIMEOUT (Pacman db.lck was not removed; verify the owner before manual recovery.)"
}

# Shared by the library and the standalone installer. Native managers own their
# locks; we only observe them. One deadline covers preflight, collision standby
# and retries, and only a manager's lock-refusal diagnostic authorizes replay.
# A new unrelated process after a failed transaction is NOT replay evidence.
_pkg_wait_until_idle () {
    local family="$1" deadline="$2" remaining announced=0
    while "_${family}_busy_manager" >/dev/null 2>&1 ||
          "_${family}_lock_actively_held" ||
          { [[ "$family" == pacman ]] && [[ -e /var/lib/pacman/db.lck ]]; }; do
        if (( ! announced )); then
            printf '%s\n' "$PKG_GUARD_WAIT" >&2
            announced=1
        fi
        remaining=$((deadline - SECONDS))
        (( remaining > 0 )) || { printf '%s\n' "$PKG_GUARD_TIMEOUT" >&2; return 124; }
        (( remaining <= 3 )) || remaining=3
        sleep "$remaining" || return "$?"
    done
    return 0
}

_pkg_lock_refused () {
    local family="$1" log="$2"
    case "$family" in
        apt) grep -Eqi 'Could not get lock|Unable to acquire.*lock|Unable to lock.*directory|dpkg frontend lock.*locked' "$log" ;;
        pacman) grep -Eqi 'unable to lock database|failed to init transaction.*lock' "$log" ;;
        dnf) grep -Eqi 'Failed to (obtain|acquire).*lock|Unable to (obtain|acquire).*lock|Another app is currently holding.*lock|can.t create transaction lock' "$log" ;;
        zypper) grep -Eqi 'System management is locked|ZYpp is locked|Failed to acquire.*lock' "$log" ;;
        *) return 1 ;;
    esac
}

# Ubuntu 26.04+ ships framework.conf.d/autoinstall_all_kernels.conf, so DKMS
# builds a module for every installed kernel. When a module cannot build for
# one of them (for example a mainline kernel kept alongside the distro kernel),
# that build fails the whole native package transaction and leaves the DKMS
# package half-configured, which then breaks every later apt call. Exclude the
# failed kernel for that exact module version through DKMS's per-kernel config
# override, and let the caller replay the transaction; the kernel keeps using
# its in-tree driver. The override is version-scoped, so a future module
# release can still build for the kernel.
#
# Returns 0 only when at least one new kernel was excluded (a retry is useful).
# A kernel whose override already exists is never retried again, so a DKMS
# whose override path is ignored cannot loop the transaction.
_dkms_recover_failed_kernels () {
    local _log="$1"
    local _conf_dir="${LINUXTOYS_DKMS_CONF_DIR:-/etc/dkms}"
    local _module _version _kernel _conf _entry _rest _recovered=0
    local -a _failures=()

    # common.postinst prints the module/version it is configuring, while a
    # kernel postinst autoinstall names it before each build; DKMS build
    # paths carry it too. Track that name so every failure maps to the
    # module actually being built, even when another module autoinstalled
    # successfully in the same run. dkms reports each failed kernel as it
    # happens and repeats the set in a summary line; both forms are
    # collected, then de-duplicated.
    mapfile -t _failures < <(
        awk '
            function remember(mod, ver) {
                if (mod != "" && ver != "") {
                    pair=mod " " ver
                    versions[mod]=ver
                }
            }
            /^[[:space:]]*Loading new / {
                line=$0
                sub(/^[[:space:]]*Loading new /, "", line)
                sub(/ DKMS files\.\.\..*$/, "", line)
                sub(/\//, " ", line)
                split(line, mv, /[[:space:]]+/)
                remember(mv[1], mv[2])
            }
            /^[[:space:]]*Autoinstall of module / {
                line=$0
                sub(/^[[:space:]]*Autoinstall of module /, "", line)
                sub(/ for kernel .*/, "", line)
                sub(/\//, " ", line)
                split(line, mv, /[[:space:]]+/)
                remember(mv[1], mv[2])
            }
            index($0, "/var/lib/dkms/") {
                line=substr($0, index($0, "/var/lib/dkms/") + length("/var/lib/dkms/"))
                n=split(line, mv, /[[:space:]\/]/)
                if (n >= 3 && mv[3] ~ /^build/) remember(mv[1], mv[2])
            }
            /module build on kernel: / {
                kernel=$0
                sub(/.*module build on kernel: /, "", kernel)
                sub(/[[:space:]].*$/, "", kernel)
                if (pair != "" && kernel != "") print pair, kernel
            }
            /Builds for the following kernel/ {
                line=$0
                sub(/.*failed:[[:space:]]*/, "", line)
                if (pair != "") {
                    count=split(line, kernels, /[[:space:]]+/)
                    for (i=1; i<=count; i++)
                        if (kernels[i] != "") print pair, kernels[i]
                }
            }
            /dkms autoinstall on .* failed for / {
                kernel=$0
                sub(/^.*dkms autoinstall on /, "", kernel)
                sub(/\/.+$/, "", kernel)
                line=$0
                sub(/^.*failed for /, "", line)
                count=split(line, mods, /[[:space:]]+/)
                for (i=1; i<=count; i++) {
                    mod=mods[i]
                    sub(/\([0-9]+\)$/, "", mod)
                    if (mod == "") continue
                    if (index(mod, "/") > 0) {
                        nv=split(mod, mv, "/")
                        mod=mv[1]
                        ver=mv[nv]
                    } else
                        ver=versions[mod]
                    if (mod != "" && ver != "" && kernel != "") print mod, ver, kernel
                }
            }
        ' "$_log" | sort -u
    )
    (( ${#_failures[@]} > 0 )) || return 1

    for _entry in "${_failures[@]}"; do
        _module="${_entry%% *}"
        _rest="${_entry#* }"
        _version="${_rest%% *}"
        _kernel="${_rest#* }"
        [[ -n "$_module" && -n "$_version" && -n "$_kernel" ]] || continue
        [[ "$_module" =~ ^[A-Za-z0-9._+-]+$ && "$_version" =~ ^[A-Za-z0-9._+~-]+$ && "$_kernel" =~ ^[A-Za-z0-9._+~-]+$ ]] || continue
        _conf="$_conf_dir/${_module}-${_version}-${_kernel}.conf"
        [[ -e "$_conf" ]] && continue
        prep_create "$_conf"
        if [[ "$(id -u)" -eq 0 ]]; then
            printf 'BUILD_EXCLUSIVE_KERNEL="^$"\n' > "$_conf" || return 1
        else
            printf 'BUILD_EXCLUSIVE_KERNEL="^$"\n' | sudo_ tee "$_conf" >/dev/null || return 1
        fi
        if [[ "$_kernel" == "$(uname -r)" ]]; then
            printf '%s\n' "The ${_module} DKMS module cannot build for the running kernel ${_kernel}; leaving that kernel to its built-in driver." >&2
        else
            printf '%s\n' "Kernel ${_kernel} is not supported by the ${_module} DKMS module; skipping it for ${_module}/${_version}." >&2
        fi
        _recovered=1
    done

    (( _recovered == 1 ))
}

# Debian 13's adduser (3.138+) runs under perl -T and resets PATH to
# /bin:/usr/bin:/sbin:/usr/sbin before logging through logger(1). Perl refuses
# a PATH component writable by others, so every package postinst that calls
# adduser dies with "Insecure directory in $ENV{PATH}" and dpkg leaves the
# package half-configured (hplip and flatpak were both hit on one host).
# Repair only those canonical root-owned binary directories and replay the
# transaction; no other path or permission is touched.
_apt_insecure_adduser_dirs () {
    local _dir _resolved _mode
    local -a _seen=()
    for _dir in /bin /usr/bin /sbin /usr/sbin; do
        [[ -e "$_dir" ]] || continue
        _resolved=$(readlink -f -- "$_dir" 2>/dev/null) || _resolved=$_dir
        [[ " ${_seen[*]} " == *" $_resolved "* ]] && continue
        _seen+=("$_resolved")
        [[ -d "$_resolved" ]] || continue
        [[ "$(stat -c '%u' -- "$_resolved" 2>/dev/null)" == "0" ]] || continue
        _mode=$(stat -c '%a' -- "$_resolved" 2>/dev/null) || continue
        (( 8#$_mode & 2 )) || continue
        printf '%s\n' "$_resolved"
    done
}

_apt_repair_insecure_adduser_path () {
    local -a _dirs=()
    mapfile -t _dirs < <(_apt_insecure_adduser_dirs)
    (( ${#_dirs[@]} > 0 )) || return 1
    printf 'Repairing world-writable system directories (%s) so package post-install scripts can run...\n' "${_dirs[*]}"
    if [[ "$(id -u)" -eq 0 ]]; then
        chmod o-w -- "${_dirs[@]}" || return 1
    elif declare -F sudo_ >/dev/null 2>&1; then
        sudo_ chmod o-w -- "${_dirs[@]}" || return 1
    else
        return 1
    fi
    [[ -z "$(_apt_insecure_adduser_dirs)" ]]
}

# Whether an APT transcript reports package-archive fetch failures caused by
# repository metadata pointing at archives its mirror no longer serves.
_apt_archive_fetch_failed () {
    grep -Eq 'Unable to fetch some archives|Hash Sum mismatch|Failed to fetch .*\.(deb|ddeb)([[:space:]]|$)' "$1"
}

# Clear cached archives and package lists so an APT refresh cannot answer "Hit"
# with the stale indexes, then fetch fresh lists with extra acquire retries.
# Returns nonzero when the refresh fails; the caller keeps its original status.
_apt_recover_stale_metadata () {
    local _lists="${LINUXTOYS_APT_LISTS_DIR:-/var/lib/apt/lists}"
    local -a _sudo=()
    if [[ "$(id -u)" -ne 0 ]]; then
        declare -F sudo_ >/dev/null 2>&1 || return 1
        _sudo=(sudo_)
    fi
    printf '%s\n' 'The APT repositories are out of sync with their package pool: the cached package lists advertise archives that are no longer available. Clearing cached indexes and archives, refreshing repository metadata and retrying...' >&2
    _LINUXTOYS_APT_FETCH_RECOVERY=1 _pkg_transaction apt "$APT_BUSY_WAIT_TIMEOUT" "${_sudo[@]}" apt-get clean || true
    if [[ -d "$_lists" ]]; then
        "${_sudo[@]}" find "$_lists" -mindepth 1 -type f -delete || true
    fi
    _LINUXTOYS_APT_FETCH_RECOVERY=1 _pkg_transaction apt "$APT_BUSY_WAIT_TIMEOUT" "${_sudo[@]}" apt-get update -o Acquire::Retries=5
}

_pkg_transaction () (
    # Subshell keeps cleanup, locale and temporary state away from the caller's
    # traps, including a sourced background updater's installer cleanup trap.
    local family="$1" timeout="$2" deadline log status attempt=0 dkms_recoveries=0 adduser_recoveries=0 apt_fetch_recoveries=0
    shift 2
    case "$family" in apt|dnf|pacman|zypper) ;; *) return 2 ;; esac
    [[ "$timeout" =~ ^[0-9]+$ ]] || return 2
    deadline=$((SECONDS + timeout))
    log=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-package.XXXXXX") || return 1
    trap 'rm -f -- "$log"' EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    export LC_ALL=C
    local -a statuses
    while true; do
        _pkg_wait_until_idle "$family" "$deadline" || return "$?"
        # Stream diagnostics to the terminal and retain just this attempt's
        # output for classification. PIPESTATUS preserves the manager's code.
        if "$@" 2>&1 | tee "$log"; then
            statuses=("${PIPESTATUS[@]}")
        else
            statuses=("${PIPESTATUS[@]}")
        fi
        status=${statuses[0]}
        (( status == 0 )) && return "${statuses[1]}"
        # Signals and authentication cancellation without a lock diagnostic
        # must never turn into another transaction.
        (( status < 128 )) || return "$status"
        # A per-kernel DKMS build failure gets one replay per newly excluded
        # kernel; unrelated failures keep the existing lock-retry verdict.
        if (( dkms_recoveries < 8 )) && _dkms_recover_failed_kernels "$log"; then
            dkms_recoveries=$((dkms_recoveries + 1))
            continue
        fi
        # A Debian 13 adduser taint failure is a host permission problem, not a
        # package failure: fix the canonical binary directories once and replay
        # the same transaction. Only apt runs adduser-mediated postinsts here.
        if (( adduser_recoveries == 0 )) && [[ "$family" == apt ]] &&
            grep -qF 'Insecure directory in $ENV{PATH}' "$log"; then
            if _apt_repair_insecure_adduser_path; then
                adduser_recoveries=1
                continue
            fi
            printf 'Could not repair the world-writable PATH directory that makes Debian adduser fail. Verify that /bin, /usr/bin, /sbin and /usr/sbin are root-owned and not writable by others.\n' >&2
        fi
        # An APT archive fetch failure (for example a 404 after a mirror moved
        # its package pool ahead of the indexes) is cured by clearing the
        # stale cached indexes/archives, refreshing and replaying once.
        if (( apt_fetch_recoveries == 0 )) && [[ "$family" == apt ]] &&
            [[ -z "${_LINUXTOYS_APT_FETCH_RECOVERY:-}" ]] &&
            _apt_archive_fetch_failed "$log"; then
            if _apt_recover_stale_metadata; then
                apt_fetch_recoveries=1
                continue
            fi
            return "$status"
        fi
        _pkg_lock_refused "$family" "$log" || return "$status"
        (( attempt < 2 )) || return "$status"
        (( SECONDS < deadline )) || return 124
        attempt=$((attempt + 1))
    done
)

# Shared bounded transaction: 124 on standby timeout, original manager/signal
# status on failure, at most two retries of diagnosed lock refusals.
pacman_transaction () {
    _pkg_transaction pacman "$PACMAN_BUSY_WAIT_TIMEOUT" "$@"
}

# Whether any apt/dpkg lock is held open by a live process right now.
# A lock file merely existing is stale evidence (crash leftovers); this is the
# bash-side equivalent of package_guard._lock_actively_held: fd links under
# /proc/<pid>/fd are matched against the lock paths, no lsof required.
_apt_lock_actively_held () {
    _proc_fd_links |
        grep -Eq '^(/var/lib/dpkg/lock(-frontend)?|/var/lib/apt/lists/lock|/var/cache/apt/archives/lock)( \(deleted\))?$'
}

# Echo the name of the native manager currently busy, else fail (empty output).
# Mirrors package_guard.busy_native_manager_process() for the debian family:
# transaction tools (apt, dpkg, ...) are proof of a transaction on their own,
# while resident daemons (packagekitd, unattended-upgr, ...) only count when
# they actively hold a package lock — those run permanently on their distros,
# so presence alone would mark every install busy.
_apt_busy_manager () {
    local _name
    for _name in apt apt-get dpkg dpkg-deb pkcon; do
        if pgrep -x "$_name" >/dev/null 2>&1; then
            echo "$_name"
            return 0
        fi
    done
    for _name in unattended-upgr apt.systemd.dai packagekitd apt-key; do
        if pgrep -x "$_name" >/dev/null 2>&1 && _apt_lock_actively_held; then
            echo "$_name"
            return 0
        fi
    done
    return 1
}

# Seconds to wait for a busy apt/dpkg before giving up, mirroring
# package_guard.BUSY_WAIT_TIMEOUT_SECONDS so both layers behave alike.
APT_BUSY_WAIT_TIMEOUT=300

# Bounded wait for the native package manager to go idle. The dispatch-time
# preflight in package_guard runs only once: a manager starting afterward —
# after the sudo prompt, a metadata refresh, a background queue job — still
# shares the dpkg locks with every repair and transaction below, so it must
# be waited for here as well, not collided with.
apt_busy_wait () {
    _pkg_wait_until_idle apt "$((SECONDS + APT_BUSY_WAIT_TIMEOUT))" ||
        die "$PKG_GUARD_TIMEOUT"
}

# Bounded standby for the dpkg/apt locks themselves, mirroring the runners'
# standby-then-timeout posture (package_guard.wait_for_idle): wait out a
# verifiable live holder — including the ones the recognized manager list
# cannot name (a foreign helper or an unlisted frontend) — so the usual
# collision resolves on its own and only an operation that is STILL running
# after the shared timeout stops the run.
apt_lock_standby () {
    _pkg_wait_until_idle apt "$((SECONDS + APT_BUSY_WAIT_TIMEOUT))"
}

# Shared bounded transaction: 124 on standby timeout, original manager/signal
# status on failure, at most two retries of diagnosed lock refusals, and one
# apt stale-metadata refresh replay on package-archive fetch failures.
apt_transaction () {
    _pkg_transaction apt "$APT_BUSY_WAIT_TIMEOUT" "$@"
}

# Run a vendor installer that performs its own native transactions (for
# example amdgpu-install) with the same lock standby and per-kernel DKMS
# recovery as the native manager wrappers. The family only classifies lock
# diagnostics; the installer still drives its own package manager.
pkg_vendor_transaction () {
    local _family _timeout
    if is_debian || is_ubuntu; then
        _family=apt; _timeout="$APT_BUSY_WAIT_TIMEOUT"
    elif is_arch || is_cachy || is_manjaro; then
        _family=pacman; _timeout="$PACMAN_BUSY_WAIT_TIMEOUT"
    elif is_suse; then
        _family=zypper; _timeout="$ZYPPER_BUSY_WAIT_TIMEOUT"
    elif is_solus; then
        _family=eopkg; _timeout="$EOPKG_BUSY_WAIT_TIMEOUT"
    else
        _family=dnf; _timeout="$DNF_BUSY_WAIT_TIMEOUT"
    fi
    _pkg_transaction "$_family" "$_timeout" "$@"
}

# One privileged metadata refresh for the managers whose cache the invoking
# user cannot populate: apt's list cache, pacman's sync databases, zypper's
# zypp cache and eopkg's repo index are all root-owned, so an unprivileged
# preflight cannot fetch them and a cold or stale cache reads as "package
# not found" even when the repository has it. Best-effort: a failed refresh
# (offline host, dead mirror) leaves the verdict to the re-run preflight,
# whose refusal carries the guidance. dnf needs no refresh — its
# unprivileged repoquery retry already fetches fresh metadata.
_refresh_native_metadata () {
    local manager="$1"
    # `$_refusal` is the caller's captured preflight verdict, which the CLI
    # prints as "Architecture preflight refused: <verdict>"; the marker is
    # therefore matched anywhere in the verdict, not anchored at the start.
    case "$manager" in
        apt)
            case "$_refusal" in
                # The preflight's machine-readable marker: this plan is curable
                # only by dpkg's i386 architecture — no amount of refreshed
                # metadata can resolve it, since the missing candidate exists
                # solely in a foreign-architecture index dpkg has not been told
                # to read (Debian's contrib steam-installer depends on Valve's
                # steam-libs-i386). Enabling the architecture BEFORE the update
                # is what lets this single refresh download the i386 index the
                # re-run preflight needs.
                *"foreign-architecture-required:i386 "*)
                    _enable_dpkg_i386_if_refused
                    ;;
                # The preflight found Debian proper with no enabled base main
                # archive: only derived suites (backports, updates, security)
                # or third-party remotes are configured. Restoring the base
                # suites before the update is what lets this single refresh
                # download the index the re-run preflight needs.
                *"repository-disabled:debian-base "*)
                    _enable_debian_base_if_refused
                    ;;
            esac
            info "Refreshing APT repository metadata"
            apt_transaction sudo_ apt-get update
            ;;
        pacman)
            case "$_refusal" in
                # The preflight's machine-readable marker: this plan is
                # curable only by pacman's multilib repository — no amount of
                # refreshed metadata can resolve it, since the candidate
                # exists solely in a repository pacman.conf has not been told
                # to read (Arch's steam lives there). Enabling the repository
                # BEFORE the synchronization is what lets this single refresh
                # download the database the re-run preflight needs.
                *"repository-disabled:multilib "*)
                    _enable_pacman_multilib_if_refused
                    ;;
            esac
            info "Synchronizing pacman package databases"
            if ! is_manjaro && ! pacman-conf --repo-list 2>/dev/null | grep -qx 'extra'; then
                # Repair a missing [extra] repository entry (fix #1255 hosts):
                # the exact -Si lookups cannot pass without it.
                prep_edit /etc/pacman.conf
                printf '\n[extra]\nInclude = /etc/pacman.d/mirrorlist\n' |
                    sudo_ tee -a /etc/pacman.conf >/dev/null
            fi
            pacman_lock_guard
            pacman_transaction sudo_ pacman -Sy --noconfirm
            ;;
        zypper)
            info "Refreshing zypper repositories"
            zypper_transaction sudo_ zypper --non-interactive refresh
            ;;
        eopkg)
            info "Updating the eopkg repository index"
            eopkg_transaction sudo_ eopkg update-repo
            ;;
    esac
}

# Enable dpkg's i386 multiarch architecture on the preflight's
# foreign-architecture-required:i386 marker. The preflight verified the host
# state itself (x86_64, i386 not among dpkg's foreign architectures) before
# emitting it, so this only acts on the marker; adding an already-enabled
# architecture is a dpkg no-op. The subsequent refresh downloads the newly
# readable i386 index before the preflight is judged again.
_enable_dpkg_i386_if_refused () {
    info "Enabling the i386 architecture for 32-bit package support"
    sudo_ dpkg --add-architecture i386
}

# Restore Debian's base archive on the preflight's
# repository-disabled:debian-base marker. The preflight verified Debian proper
# and scanned every enabled one-line/deb822 source before emitting it, so a
# host with only trixie-backports or third-party remotes configured cannot
# resolve packages shipped solely by main (issue #1673: ufw/gufw).
#
# A dedicated debian-base.sources leaves user files untouched — including a
# debian.sources that carries only backports. The mirror hook matches the
# libfuse2t64 download path; the transaction records the created/edited file,
# so a revert removes it. The subsequent refresh downloads the base index the
# re-run preflight needs.
_enable_debian_base_if_refused () {
    local _mirror="${LINUXTOYS_DEBIAN_MIRROR:-https://deb.debian.org/debian}"
    local _source_file="${LINUXTOYS_DEBIAN_BASE_SOURCES:-/etc/apt/sources.list.d/debian-base.sources}"
    local _codename="${VERSION_CODENAME:-}" _suites _security=""
    if [[ -z "$_codename" && -r /etc/os-release ]]; then
        _codename=$(sed -n 's/^VERSION_CODENAME=//p' /etc/os-release |
            head -n 1 | tr -d '"')
    fi
    if [[ ! "$_codename" =~ ^[a-z]+$ ]]; then
        _codename=""
    fi
    case "$_codename" in
        "")
            # os-release always names a Debian codename; this is only a floor
            # for a damaged release file.
            _suites="stable"
            ;;
        sid|unstable|testing)
            _suites="$_codename"
            ;;
        *)
            _suites="$_codename ${_codename}-updates"
            _security="$_codename-security"
            ;;
    esac
    if [[ -e "$_source_file" ]]; then
        prep_edit "$_source_file"
    else
        prep_create "$_source_file"
    fi
    info "Restoring Debian's main APT archive source"
    {
        cat <<EOF
Types: deb
URIs: $_mirror
Suites: $_suites
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
        if [[ -n "$_security" ]]; then
            cat <<EOF

Types: deb
URIs: https://security.debian.org/debian-security
Suites: $_security
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
        fi
    } | sudo_ tee "$_source_file" >/dev/null
}

# Append pacman's multilib repository on the preflight's
# repository-disabled:multilib marker. The preflight verified the host state
# itself (x86_64, no multilib repository among pacman-conf's listed repos)
# and the package's official multilib residence against Arch's package
# metadata before emitting it, so this only acts on the marker; the stanza
# mirrors scripts/repos/multilib.sh, and current arch pacman.conf ships no
# multilib block at all — commented or otherwise — so appending is correct on
# both old and new layouts. The subsequent refresh downloads the newly
# readable multilib database before the preflight is judged again.
_enable_pacman_multilib_if_refused () {
    info "Enabling the multilib repository for 32-bit package support"
    printf '\n[multilib]\nInclude = /etc/pacman.d/mirrorlist\n' |
        sudo_ tee -a /etc/pacman.conf >/dev/null
}

# APT preference files the manager actually reads: the main preferences file
# and the entries of the preferences directory. APT ignores backup, dpkg
# remnant and non-conforming filenames, so they are skipped here as well.
_apt_preference_files () {
    local file name
    [[ -f /etc/apt/preferences && -r /etc/apt/preferences ]] && printf '%s\n' /etc/apt/preferences
    [[ -d /etc/apt/preferences.d ]] || return 0
    for file in /etc/apt/preferences.d/*; do
        [[ -f "$file" && -r "$file" ]] || continue
        name="${file##*/}"
        # APT only reads names made of alphanumerics, hyphen and underscore,
        # with no extension or the .pref one (apt_preferences(5)).
        [[ "$name" =~ ^[A-Za-z0-9_-]+(\.pref)?$ ]] || continue
        printf '%s\n' "$file"
    done
}

# Whether one preference stanza pins PACKAGE below zero. The Package field
# carries one or more shell-style patterns (a bare '*' matches everything);
# the Pin-Priority field is the signed number that decides installation.
_apt_pref_stanza_blocks () {
    local package="$1" packages="$2" priority="$3" pattern
    local -a patterns=()
    [[ -n "$packages" && -n "$priority" ]] || return 1
    [[ "$priority" =~ ^[+-]?[0-9]+$ ]] || return 1
    (( priority < 0 )) || return 1
    # read -a splits the Package field without pathname expansion, so a '*'
    # wildcard stays a pattern instead of expanding to the working directory.
    read -r -a patterns <<< "$packages"
    for pattern in "${patterns[@]}"; do
        # shellcheck disable=SC2053 # apt documents glob patterns here.
        [[ "$package" == $pattern ]] && return 0
    done
    return 1
}

# Whether one preference file contains a stanza that pins PACKAGE below zero.
# Stanzas are blank-line separated Debian control paragraphs; continuation
# lines extend the previous field.
_apt_pref_file_blocks () {
    local file="$1" package="$2"
    local line key value packages="" priority="" last_key="" stanza=0
    while IFS= read -r line || [[ -n "$line" ]]; do
        # Comment-only lines are ignored without ending the stanza; a trailing
        # comment after a field value is stripped below.
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        line="${line%%#*}"
        if [[ -z "${line//[[:space:]]/}" ]]; then
            if (( stanza )) && _apt_pref_stanza_blocks "$package" "$packages" "$priority"; then
                return 0
            fi
            packages="" priority="" last_key="" stanza=0
            continue
        fi
        if [[ "$line" =~ ^[[:space:]] && -n "$last_key" ]]; then
            value="${line#"${line%%[![:space:]]*}"}"
            case "$last_key" in
                package) packages="${packages:+$packages }$value" ;;
                priority) priority="${priority:+$priority }$value" ;;
            esac
            continue
        fi
        [[ "$line" == *:* ]] || { last_key=""; continue; }
        key="${line%%:*}"
        value="${line#*:}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        last_key=""
        case "${key,,}" in
            package)
                packages="${packages:+$packages }$value"
                last_key="package"
                ;;
            pin-priority)
                priority="$value"
                last_key="priority"
                ;;
        esac
        stanza=1
    done < "$file"
    (( stanza )) && _apt_pref_stanza_blocks "$package" "$packages" "$priority"
}

# Whether APT currently has no installation candidate for PACKAGE. A negative
# pin stanza alone does not prove a block: another preference can outrank it.
# The refusal this helper repairs is exactly the no-candidate state, so the
# scan is only acted on when APT confirms it.
_apt_has_no_candidate () {
    local package="$1" policy
    policy=$(LC_ALL=C apt-cache policy "$package" 2>/dev/null) || return 1
    grep -Eq '^[[:space:]]*Candidate:[[:space:]]*\(none\)[[:space:]]*$' <<< "$policy"
}

# Lift negative APT preference pins that make PACKAGE uninstallable.
#
# Ubuntu derivatives occasionally forbid a package through APT preferences
# instead of omitting it from the repositories: Linux Mint ships
# /etc/apt/preferences.d/nosnap.pref with "Pin-Priority: -10" for snapd, so
# apt-cache hides the candidate and apt-get refuses with "Package 'snapd' has
# no installation candidate" although every version is in the configured
# lists. Only a script that intentionally installs the blocked feature calls
# this, so the distro policy is overridden solely for the user's explicit
# request. Files are moved through prep_rm: the original stays beside them as
# .bak and the transaction records the removal, so a later revert restores the
# pin. The file is the unit APT reads, so a combined preference such as
# Modicia OS's noflatpak-nosnap.pref is removed whole, like the Flatpak
# bootstrap already does for that file.
apt_unblock_package () {
    local package="$1" file
    local -a blocked=()
    [[ -n "$package" ]] || return 0
    while IFS= read -r file; do
        [[ -n "$file" ]] || continue
        _apt_pref_file_blocks "$file" "$package" && blocked+=("$file")
    done < <(_apt_preference_files)
    (( ${#blocked[@]} )) || return 0
    _apt_has_no_candidate "$package" || return 0
    for file in "${blocked[@]}"; do
        info "Removing the APT preferences entry that blocks $package: $file"
        prep_rm "$file"
    done
    return 0
}

# Remove the machine-readable recovery marker from a preflight refusal.
# Markers drive one privileged metadata-recovery pass and must never reach
# user-facing output, including the branches that skip recovery. The captured
# verdict carries the CLI's "Architecture preflight refused: " prefix, so the
# marker is removed wherever it appears instead of being anchored to the start.
_strip_preflight_marker () {
    local _refusal="$1"
    _refusal=${_refusal/foreign-architecture-required:i386 }
    _refusal=${_refusal/repository-disabled:multilib }
    _refusal=${_refusal/repository-disabled:debian-base }
    printf '%s\n' "$_refusal"
}

# Packages-preflight with the root-owned-cache recovery path, shared by every
# manager whose cache lives under root (apt, pacman, zypper, eopkg). The
# first preflight stays unprivileged — a refusal still exits before any
# authentication. Policy refusals (exit 2: package options, explicit
# foreign-ISA requests, unsupported backends) never reach the refresh. On an
# availability refusal (exit 1), one privileged metadata refresh per run
# runs, and the preflight is judged again normally — a genuinely missing
# package still refuses exactly as before. timefix heals clock-skewed
# refresh failures at askpass.
_metadata_recovered_preflight () {
    local manager="$1"; shift
    : "${arch_preflight_refused:=Refusing operation: architecture/availability preflight failed}"
    local _refusal _status=0
    # `var=$(cmd) || status=$?` keeps the real exit status without tripping
    # set -e (the runners generate `set -eo pipefail`).
    _refusal=$(python3 "$SCRIPT_DIR/app/architecture_cli.py" packages "$manager" "$@" 2>&1) || _status=$?
    (( _status == 0 )) && return 0
    if (( _status != 1 )) || [ -n "${LINUXTOYS_METADATA_BOOTSTRAPPED:-}" ]; then
        _strip_preflight_marker "$_refusal" >&2
        die "$arch_preflight_refused"
    fi
    LINUXTOYS_METADATA_BOOTSTRAPPED=1
    askpass
    _refresh_native_metadata "$manager" || true
    # The recovery may still leave the plan refusing (a dead mirror, a disabled
    # repository component). Judge again with the first pass's capture idiom —
    # `var=$(cmd) || status=$?` keeps the real exit status under set -e — and
    # print the stripped refusal: the machine-readable marker the recovery
    # consumed must not leak into user-facing output.
    _refusal= _status=0
    _refusal=$(python3 "$SCRIPT_DIR/app/architecture_cli.py" packages "$manager" "$@" 2>&1) || _status=$?
    (( _status == 0 )) && return 0
    _strip_preflight_marker "$_refusal" >&2
    die "$arch_preflight_refused"
}

# dnf parses every configured repository before resolving the requested name,
# so one repo file the invoking user cannot read makes the unprivileged
# metadata preflight fail with EACCES even though the privileged install
# transaction can read it. LinuxToys builds before the broker child-umask fix
# created such root-only 0600 files when a script wrote a repository through
# sudo; vendor instructions and manual setups can produce the same mode.
# The first preflight stays unprivileged, so policy refusals never
# authenticate; only an availability refusal on such a host earns one
# read-only retry under the broker's root identity — the identity the install
# transaction itself uses. No package operation starts before the gate
# passes, and no repository permissions or contents are changed.
_dnf_repo_configs_unreadable () {
    local _repo_dir="${LINUXTOYS_DNF_REPOS_DIR:-/etc/yum.repos.d}"
    local _repo
    for _repo in "$_repo_dir"/*.repo; do
        [[ -f "$_repo" && ! -r "$_repo" ]] && return 0
    done
    return 1
}

_dnf_architecture_check () {
    : "${arch_preflight_refused:=Refusing operation: architecture/availability preflight failed}"
    local _refusal _status=0
    # Keep the first judgement unprivileged: policy refusals (exit 2) never
    # authenticate. Only an availability refusal on a host whose repo config
    # the user cannot read earns the read-only root retry.
    _refusal=$(python3 "$SCRIPT_DIR/app/architecture_cli.py" packages dnf "$@" 2>&1) || _status=$?
    (( _status == 0 )) && return 0
    if (( _status == 1 )) && _dnf_repo_configs_unreadable; then
        sudo_ python3 "$SCRIPT_DIR/app/architecture_cli.py" packages dnf "$@" || \
            die "$arch_preflight_refused"
        return 0
    fi
    printf '%s\n' "$_refusal" >&2
    die "$arch_preflight_refused"
}

# Run `apt-get check` with the guard's UPD_SERVICE/sudo_ split, echoing its
# diagnostics so callers can recognize an interrupted dpkg frontend while
# keeping the exit status intact.
_apt_check_output () (
    export LC_ALL=C
    local _out _status=0
    if [ "${UPD_SERVICE:-0}" = "1" ]; then
        _out=$(apt-get check 2>&1) || _status=$?
        if (( _status == 0 )); then
            printf '%s' "$_out"
            return 0
        fi
        _status=0
    fi
    _out=$(sudo_ apt-get check 2>&1) || _status=$?
    printf '%s' "$_out"
    return "$_status"
)

# True when apt's own diagnostics identify the interrupted-dpkg state that
# only `dpkg --configure -a` can clear. `dpkg --audit` can be silent for this
# state (notably after a killed frontend), so the apt verdict is authoritative.
_apt_dpkg_interrupted () {
    local _output="$1"
    [[ "$_output" == *"dpkg was interrupted"* || "$_output" == *"dpkg --configure -a"* ]]
}

# Run `dpkg --configure -a` through the bounded apt transaction wrapper,
# preserving the guard's UPD_SERVICE/sudo_ fallback.
_apt_configure_dpkg () {
    if [ "${UPD_SERVICE:-0}" = "1" ]; then
        if apt_transaction dpkg --configure -a; then
            return 0
        fi
    fi
    apt_transaction sudo_ dpkg --configure -a
}

# Run `apt-get --fix-broken install -y` with the same service/sudo split,
# echoing the transaction output so callers can classify a dpkg interruption
# and show the apt diagnostics.
_apt_fix_broken_output () (
    export LC_ALL=C
    if [ "${UPD_SERVICE:-0}" = "1" ]; then
        apt_transaction apt-get --fix-broken install -y 2>&1
    else
        apt_transaction sudo_ apt-get --fix-broken install -y 2>&1
    fi
)

interrupted_apt_guard () {
    apt_busy_wait
    # Repair the adduser PATH precondition before dpkg runs any postinst. A
    # world-writable /usr/bin or /usr/sbin otherwise fails the first package
    # that calls adduser and leaves dpkg half-configured before we even get a
    # transaction log to react to.
    _apt_repair_insecure_adduser_path || true
    local needs_repair=0 dpkg_recoveries=0 check_output check_status fix_output fix_status

    if [ -n "$(dpkg --audit 2>/dev/null)" ]; then
        info "$PKG_GUARD_AUDIT"
        _apt_configure_dpkg || die "$(_pkg_guard_apt_failure "$PKG_GUARD_AUDIT_FAIL")"
        dpkg_recoveries=1
        needs_repair=1
    fi
    # A failing apt-get check is ambiguous: broken dependencies look the
    # same as a dpkg lock held by a manager that started between the
    # dispatch preflight and this guard. Busy managers are waited out and
    # live holders stood by for — standby-then-timeout, like the runners —
    # with the verdict re-run after every wait; only an idle-manager
    # failure counts as breakage, so a repair is never misdiagnosed from
    # (or raced against) a live lock, which is how a healthy system got
    # the "manual intervention required" failure.
    while true; do
        check_status=0
        check_output=$(_apt_check_output) || check_status=$?
        if (( check_status == 0 )); then
            break
        fi
        if (( dpkg_recoveries == 0 )) && _apt_dpkg_interrupted "$check_output"; then
            dpkg_recoveries=1
            info "$PKG_GUARD_AUDIT"
            _apt_configure_dpkg || die "$(_pkg_guard_apt_failure "$PKG_GUARD_AUDIT_FAIL")"
            continue
        fi
        apt_busy_wait
        if _apt_lock_actively_held; then
            info "$PKG_GUARD_WAIT"
            apt_lock_standby || \
                die "$PKG_GUARD_TIMEOUT"
            # A holder released; re-verify the verdict against the now-free locks.
            continue
        fi
        # The wait is over with no verifiable holder: re-run the verdict once,
        # since the wait may have covered exactly the transaction that failed
        # the previous attempt.
        check_status=0
        check_output=$(_apt_check_output) || check_status=$?
        if (( check_status != 0 )); then
            if (( dpkg_recoveries == 0 )) && _apt_dpkg_interrupted "$check_output"; then
                dpkg_recoveries=1
                info "$PKG_GUARD_AUDIT"
                _apt_configure_dpkg || die "$(_pkg_guard_apt_failure "$PKG_GUARD_AUDIT_FAIL")"
                continue
            fi
            info "$PKG_GUARD_BROKEN"
            needs_repair=1
        fi
        break
    done

    if [ "$needs_repair" -eq 1 ]; then
        apt_busy_wait
        fix_status=0
        fix_output=$(_apt_fix_broken_output) || fix_status=$?
        [[ -z "$fix_output" ]] || printf '%s\n' "$fix_output"
        if (( fix_status != 0 )) && (( dpkg_recoveries == 0 )) && _apt_dpkg_interrupted "$fix_output"; then
            dpkg_recoveries=1
            info "$PKG_GUARD_AUDIT"
            _apt_configure_dpkg || die "$(_pkg_guard_apt_failure "$PKG_GUARD_AUDIT_FAIL")"
            fix_status=0
            fix_output=$(_apt_fix_broken_output) || fix_status=$?
            [[ -z "$fix_output" ]] || printf '%s\n' "$fix_output"
        fi
        (( fix_status == 0 )) || die "$(_pkg_guard_apt_failure "$PKG_GUARD_BROKEN_FAIL")"
        check_status=0
        _apt_check_output >/dev/null || check_status=$?
        (( check_status == 0 )) || die "$(_pkg_guard_apt_failure "$PKG_GUARD_BROKEN_PENDING")"
    fi
}

# Guards against dnf, zypper and eopkg collisions, mirroring the same
# standby+timeout posture the runners take for these families:
# "fedora" → dnf, "suse" → zypper, "solus" → eopkg in package_guard. Solus
# has no standalone lock file to vet (package_guard keeps no lock entry for
# it either), so eopkg is process-evidence only; dnf and zypper keep
# actively-held lock scans so a late-starting manager still shows up.

_dnf_lock_actively_held () {
    _proc_fd_links |
        grep -Eq '^(/var/lib/dnf/rpmdb\.lock|/run/dnf\.pid|/var/lib/dnf/lock)( \(deleted\))?$'
}

_dnf_busy_manager () {
    local _name
    for _name in dnf dnf5 yum; do
        if pgrep -x "$_name" >/dev/null 2>&1; then
            echo "$_name"
            return 0
        fi
    done
    for _name in dnf-automatic; do
        if pgrep -x "$_name" >/dev/null 2>&1 && _dnf_lock_actively_held; then
            echo "$_name"
            return 0
        fi
    done
    return 1
}

DNF_BUSY_WAIT_TIMEOUT=300

dnf_busy_wait () {
    _pkg_wait_until_idle dnf "$((SECONDS + DNF_BUSY_WAIT_TIMEOUT))" ||
        die "$PKG_GUARD_TIMEOUT"
}

dnf_lock_standby () {
    _pkg_wait_until_idle dnf "$((SECONDS + DNF_BUSY_WAIT_TIMEOUT))"
}

# Shared bounded transaction: 124 on standby timeout, original manager/signal
# status on failure, at most two retries of diagnosed lock refusals.
dnf_transaction () {
    _pkg_transaction dnf "$DNF_BUSY_WAIT_TIMEOUT" "$@"
}

_zypper_lock_actively_held () {
    _proc_fd_links |
        grep -Eq '^(/run/zypp\.pid|/var/run/zypp\.pid)( \(deleted\))?$'
}

_zypper_busy_manager () {
    local _name
    for _name in zypper; do
        if pgrep -x "$_name" >/dev/null 2>&1; then
            echo "$_name"
            return 0
        fi
    done
    for _name in zypp-refresh; do
        if pgrep -x "$_name" >/dev/null 2>&1 && _zypper_lock_actively_held; then
            echo "$_name"
            return 0
        fi
    done
    return 1
}

ZYPPER_BUSY_WAIT_TIMEOUT=300

zypper_busy_wait () {
    _pkg_wait_until_idle zypper "$((SECONDS + ZYPPER_BUSY_WAIT_TIMEOUT))" ||
        die "$PKG_GUARD_TIMEOUT"
}

zypper_lock_standby () {
    _pkg_wait_until_idle zypper "$((SECONDS + ZYPPER_BUSY_WAIT_TIMEOUT))"
}

# Shared bounded transaction: 124 on standby timeout, original manager/signal
# status on failure, at most two retries of diagnosed lock refusals.
zypper_transaction () {
    _pkg_transaction zypper "$ZYPPER_BUSY_WAIT_TIMEOUT" "$@"
}

# Echo the name of the eopkg manager currently busy, else fail (empty output).
# Solus keeps no vettable lock file (package_guard._FAMILY_LOCK_FILES has no
# "solus" entry on purpose), so a running eopkg IS the transaction evidence,
# the same conservative signal the runner counts on.
_eopkg_busy_manager () {
    if pgrep -x eopkg >/dev/null 2>&1; then
        echo "eopkg"
        return 0
    fi
    return 1
}

EOPKG_BUSY_WAIT_TIMEOUT=300

eopkg_busy_wait () {
    local _manager
    if ! _manager=$(_eopkg_busy_manager); then
        return 0
    fi
    info "$(_pkg_guard_fmt "$PKG_GUARD_WAIT_NAMED" "$_manager")"
    local _waited=0
    while _manager=$(_eopkg_busy_manager); do
        if (( _waited >= EOPKG_BUSY_WAIT_TIMEOUT )); then
            die "$(_pkg_guard_fmt "$PKG_GUARD_TIMEOUT_NAMED" "$_manager")"
        fi
        sleep 3
        _waited=$((_waited + 3))
    done
    # The idle exit probes the manager once more and its failed assignment is
    # nonzero; scripts commonly run under set -e (the TUI runner generates
    # 'set -eo pipefail'), so the success path must end with success.
    return 0
}

# Run $@ as one native eopkg transaction with the runners' standby+timeout
# recovery; same contract as dnf_transaction, without the fd standby (no
# standalone lock file to probe on Solus).
eopkg_transaction () {
    while true; do
        local _status=0
        "$@" || _status=$?
        if [ "$_status" -eq 0 ]; then
            return 0
        fi
        if _eopkg_busy_manager >/dev/null 2>&1; then
            eopkg_busy_wait
            # Idles or dies with the parity timeout message; retry below.
        else
            # Not attributable to a running manager; the caller's existing
            # error message applies, with the same status a bare transaction
            # call would have produced.
            return "$_status"
        fi
    done
}

# The "ostree" family cannot use the process/lock evidence pacman and apt
# scan for: the transaction tool, the automatic-updater daemon (comm
# "rpm-ostree-auto") and the startable system daemon (rpm-ostreed runs
# `rpm-ostree start-daemon`) all share ONE comm name, and rpm-ostreed holds
# its sysroot locks in a private mount namespace (MountFlags=slave), so
# host-visible /proc never shows them. Mirrors
# package_guard._rpm_ostree_transaction_active: presence merely gates the
# authoritative `rpm-ostree status` probe, whose header carries the daemon's
# own classification ("State: idle" between transactions, even with a staged
# deployment pending reboot; "State: busy" while one runs).
_rpm_ostree_status_busy () {
    local _state _line
    if command -v timeout >/dev/null 2>&1; then
        # A hung status RPC would stall the wait loop; never block on the
        # probe itself, exactly like the runner's 25s subprocess timeout.
        _state=$(timeout 25 rpm-ostree status 2>/dev/null) || return 1
    else
        _state=$(rpm-ostree status 2>/dev/null) || return 1
    fi
    while IFS= read -r _line; do
        # Same left-trim the runner's strip() applies before matching.
        _line="${_line#"${_line%%[![:space:]]*}"}"
        case "${_line,,}" in
            state:*)
                # The first State: line is the verdict; match loosely enough
                # for future qualifiers ("State: busy (commit...)").
                [[ "${_line,,}" == *"busy"* ]] && return 0
                return 1
                ;;
        esac
    done <<< "$_state"
    return 1
}

# Echo the name of the rpm-ostree manager currently busy, else fail (empty
# output). Mirrors package_guard.busy_native_manager_process() for the
# "ostree" family: a comm-bearing process only licenses the daemon-state
# probe, and the verdict is the daemon's own.
_rpm_ostree_busy_manager () {
    if ! pgrep -x rpm-ostree >/dev/null 2>&1 && \
       ! pgrep -x rpm-ostree-auto >/dev/null 2>&1; then
        return 1
    fi
    if _rpm_ostree_status_busy; then
        echo "rpm-ostree"
        return 0
    fi
    return 1
}

RPM_OSTREE_BUSY_WAIT_TIMEOUT=300

rpm_ostree_busy_wait () {
    local _manager
    if ! _manager=$(_rpm_ostree_busy_manager); then
        return 0
    fi
    info "$(_pkg_guard_fmt "$PKG_GUARD_WAIT_NAMED" "$_manager")"
    local _waited=0
    while _manager=$(_rpm_ostree_busy_manager); do
        if (( _waited >= RPM_OSTREE_BUSY_WAIT_TIMEOUT )); then
            die "$(_pkg_guard_fmt "$PKG_GUARD_TIMEOUT_NAMED" "$_manager")"
        fi
        sleep 3
        _waited=$((_waited + 3))
    done
    # The idle exit probes the manager once more and its failed assignment is
    # nonzero; scripts commonly run under set -e (the TUI runner generates
    # 'set -eo pipefail'), so the success path must end with success.
    return 0
}

# Run $@ as one rpm-ostree transaction with the runners' standby+timeout
# recovery; same contract as eopkg_transaction, with the daemon's own busy
# state as the only collision evidence (no fds or lock files to scan).
# rpm-ostree transactions are re-runnable: a refused `install`/`update`
# stages nothing, so the retried attempt is safe after the daemon goes idle.
rpm_ostree_transaction () {
    while true; do
        local _status=0
        "$@" || _status=$?
        if [ "$_status" -eq 0 ]; then
            return 0
        fi
        if _rpm_ostree_busy_manager >/dev/null 2>&1; then
            rpm_ostree_busy_wait
            # Idles or dies with the parity timeout message; retry below.
        else
            # Not attributable to the daemon; the caller's existing error
            # message applies, with the same status a bare transaction call
            # would have produced.
            return "$_status"
        fi
    done
}

# Query success alone does not mean installed: dpkg also retains conffiles and
# interrupted states. A bare package name also returns one row per installed
# architecture on multiarch hosts, so validate every row and aggregate them:
# any interrupted instance keeps the package recoverable/removable, a fully
# installed instance means it is present, and only absence/conffiles count as
# missing. Rows for different package names are an ambiguous pattern, not a
# multiarch match, and stay fail-closed.
_pkg_dpkg_state () {
    local _db="${DPKG_ADMINDIR:-${DPKG_ROOT:-}/var/lib/dpkg}"
    local _rows _name _arch _state _status=0
    local _first_name="" _installed="" _incomplete="" _absent="" _seen=0
    # dpkg-query otherwise treats a missing database like an absent package.
    [[ -f "$_db/status" && -r "$_db/status" ]] || return 2
    # A non-whitespace field separator keeps an empty Architecture field (the
    # virtual-package row) from collapsing into the next field, which a tab
    # does because read(1) folds adjacent IFS whitespace.
    _rows=$(dpkg-query --admindir="$_db" --show \
        --showformat='${Package}|${Architecture}|${Status}\n' -- "$1" 2>/dev/null) || _status=$?
    if [[ $_status -eq 1 && -z "$_rows" ]]; then
        printf '%s\n' absent
        return 0
    fi
    [[ $_status -eq 0 && -n "$_rows" ]] || return 2
    while IFS='|' read -r _name _arch _state; do
        [[ -n "$_name" ]] || return 2
        if [[ -z "$_first_name" ]]; then
            _first_name="$_name"
        elif [[ "$_name" != "$_first_name" ]]; then
            return 2
        fi
        # A name that only exists as a virtual package (provided by another
        # package) has no architecture row of its own: dpkg-query reports it
        # as "unknown ok not-installed" with an empty architecture. It is not
        # installed under that name, so treat it as absent; the package
        # manager resolves its provider on install, and an already-present
        # provider makes that a no-op.
        if [[ -z "$_arch" ]]; then
            [[ "$_state" == "unknown ok not-installed" ]] || return 2
            _seen=1
            _absent="${_absent:-$_state}"
            continue
        fi
        [[ "$_state" =~ ^(unknown|install|hold|deinstall|purge)\ (ok|reinstreq)\ (not-installed|config-files|half-installed|unpacked|half-configured|triggers-awaited|triggers-pending|installed)$ ]] || return 2
        _seen=1
        case "$_state" in
            *" ok installed")
                _installed="$_state" ;;
            *" ok not-installed"|*" ok config-files")
                _absent="${_absent:-$_state}" ;;
            *)
                _incomplete="${_incomplete:-$_state}" ;;
        esac
    done <<< "$_rows"
    (( _seen )) || return 2
    if [[ -n "$_incomplete" ]]; then
        printf '%s\n' "$_incomplete"
    elif [[ -n "$_installed" ]]; then
        printf '%s\n' "$_installed"
    elif [[ -n "$_absent" ]]; then
        printf '%s\n' "$_absent"
    else
        return 2
    fi
}

pkg_exists () {
    pkg_found=()
    pkg_notfound=()
    _pkg_dpkg_incomplete=()
    local _dpkg_state

    for pak in "$@"; do
        if is_debian || is_ubuntu; then
            if ! _dpkg_state=$(_pkg_dpkg_state "$pak"); then
                pkg_found=()
                pkg_notfound=()
                _pkg_dpkg_incomplete=()
                die "Unable to determine dpkg package state for: $pak"
            fi
            case "$_dpkg_state" in
                absent|*" ok not-installed"|*" ok config-files")
                    pkg_notfound+=("$pak") ;;
                *" ok installed")
                    pkg_found+=("$pak") ;;
                *)
                    # Install must reach interrupted_apt_guard; removal must
                    # still be able to remove a partially installed package.
                    pkg_notfound+=("$pak")
                    _pkg_dpkg_incomplete+=("$pak") ;;
            esac
        elif is_arch || is_cachy || is_manjaro; then
            if pacman -Qi "$pak" &>/dev/null; then
                pkg_found+=("$pak")
            else
                pkg_notfound+=("$pak")
            fi
        elif is_fedora || is_ostree || is_suse || is_rhel; then
            if rpm -qi "$pak" &>/dev/null; then
                pkg_found+=("$pak")
            else
                pkg_notfound+=("$pak")
            fi
        elif is_solus; then
            # Match the package column exactly: grep -w also matches sibling
            # packages whose names contain the word (jq-devel for jq), which
            # made pkg_install skip a package whose command was still absent.
            if eopkg list-installed 2>/dev/null \
                | awk -v package="$pak" '$1 == package { found = 1; exit } END { exit !found }'; then
                pkg_found+=("$pak")
            else
                pkg_notfound+=("$pak")
            fi
        fi
    done
}

pkg_install () {
    # Handle --ignore-appends, --ostreecheck, --allowerasing, --bypass and --no-recommends flags
    local _ignore_appends=0
    local _ostreecheck=0
    local _allowerasing=0
    local _bypass=0
    local _no_recommends=0
    local _bun_pkg
    local -a _filtered_args=()

    for arg in "$@"; do
        if [[ "$arg" == "--ignore-appends" ]]; then
            _ignore_appends=1
        elif [[ "$arg" == "--ostreecheck" ]]; then
            _ostreecheck=1
        elif [[ "$arg" == "--allowerasing" ]]; then
            _allowerasing=1
        elif [[ "$arg" == "--bypass" ]]; then
            _bypass=1
        elif [[ "$arg" == "--no-recommends" ]]; then
            _no_recommends=1
        else
            _filtered_args+=("$arg")
        fi
    done

    # A native/AUR Bun package puts its global binaries in $HOME/.bun/bin too;
    # configure that PATH before the installed-state early return.
    for _bun_pkg in "${_filtered_args[@]}"; do
        if _bun_package_name "$_bun_pkg"; then
            _bun_ensure_path
            break
        fi
    done

    pkg_exists "${_filtered_args[@]}"
    [[ ${#pkg_found[@]} -gt 0 ]] && echo "Packages ${pkg_found[*]} already installed, skipping."
    [[ ${#pkg_notfound[@]} -eq 0 ]] && return 0
    local to_install="${pkg_notfound[*]}"
    local architecture_manager
    if is_debian || is_ubuntu; then architecture_manager=apt
    elif is_arch || is_cachy || is_manjaro; then architecture_manager=pacman
    elif is_suse; then architecture_manager=zypper
    elif is_solus; then architecture_manager=eopkg
    else architecture_manager=dnf; fi
    # The root-owned-cache managers recover from a cold or stale cache before
    # a verdict is issued; dnf's unprivileged retry already fetches fresh
    # metadata, and only an unreadable repository config routes it through the
    # broker's root identity (see _dnf_architecture_check).
    case "$architecture_manager" in
        apt|pacman|zypper|eopkg)
            _metadata_recovered_preflight "$architecture_manager" "${pkg_notfound[@]}"
            ;;
        dnf)
            _dnf_architecture_check "${pkg_notfound[@]}"
            ;;
        *)
            _architecture_check packages "$architecture_manager" "${pkg_notfound[@]}"
            ;;
    esac
    askpass
    (( _bypass )) || runner_lock "package-transaction"
    if is_debian || is_ubuntu; then
        interrupted_apt_guard
        if [[ ${#_pkg_dpkg_incomplete[@]} -gt 0 ]]; then
            # Recovery may have finished pre-existing packages. Do not record
            # them as new installs (and later remove them during reversal).
            pkg_exists "${pkg_notfound[@]}"
            [[ ${#_pkg_dpkg_incomplete[@]} -eq 0 ]] || die "$PKG_GUARD_AUDIT_FAIL"
            if [[ ${#pkg_notfound[@]} -eq 0 ]]; then
                (( _bypass )) || runner_unlock
                return 0
            fi
            to_install="${pkg_notfound[*]}"
        fi
        if (( _no_recommends )); then
            apt_transaction sudo_ apt-get install -y --no-install-recommends "${pkg_notfound[@]}" || fatal "Failed to install $to_install"
        else
            apt_transaction sudo_ apt-get install -y "${pkg_notfound[@]}" || fatal "Failed to install $to_install"
        fi
        [[ $_ignore_appends -eq 0 ]] && _append_transmap "pkg $to_install"
    elif is_arch || is_cachy || is_manjaro; then
        if ! is_manjaro; then
            if ! pacman-conf --repo-list 2>/dev/null | grep -qx 'extra'; then
                prep_edit /etc/pacman.conf
                printf '\n[extra]\nInclude = /etc/pacman.d/mirrorlist\n' |
                    sudo_ tee -a /etc/pacman.conf >/dev/null
            fi
            # fix #1255
            if [[ ! -e /var/lib/pacman/sync/extra.db ]]; then
                pacman_lock_guard
                pacman_transaction sudo_ pacman -Sy --noconfirm || die "Failed to synchronize package databases"
            fi
        fi
        local _pacman_pkgs=()
        local _paru_pkgs=()
        local -a _pacman_args=(-S --noconfirm)
        # pacman has no --allowerasing. --ask=4 answers its conflict question
        # with "remove the conflicting package", which is the same intent;
        # --noconfirm alone would decline it and fail the transaction.
        (( _allowerasing )) && _pacman_args+=("--ask=4")
        for pak in "${pkg_notfound[@]}"; do
            # Use an exact sync-db lookup so AUR-only packages are not misclassified.
            if pacman -Si "$pak" &>/dev/null; then
                _pacman_pkgs+=("$pak")
            else
                _paru_pkgs+=("$pak")
            fi
        done
        local to_install_pacman="${_pacman_pkgs[*]}"
        local to_install_paru="${_paru_pkgs[*]}"
        # check for lock before installing
        if [ -n "$to_install_pacman" ]; then
            if is_manjaro; then
                pacman_lock_guard
                pacman_transaction sudo_ pamac install --no-confirm "${_pacman_pkgs[@]}" || fatal "Failed to install $to_install_pacman"
                [[ $_ignore_appends -eq 0 ]] && _append_transmap "pkg $to_install_pacman"
            else
                pacman_lock_guard
                pacman_transaction sudo_ pacman "${_pacman_args[@]}" "${_pacman_pkgs[@]}" || fatal "Failed to install $to_install_pacman"
                [[ $_ignore_appends -eq 0 ]] && _append_transmap "pkg $to_install_pacman"
            fi
        fi
        if [ -n "$to_install_paru" ]; then
            if is_manjaro; then
                (( _bypass )) || runner_unlock
                pacman_lock_guard
                _lt_priv_with_shim pacman_transaction pamac build --no-confirm "${_paru_pkgs[@]}" || die "Failed to install $to_install_paru"
                (( _bypass )) || runner_lock "package-transaction"
            else
                (( _bypass )) || runner_unlock
                if ! command -v paru &>/dev/null; then
                    if question "Installer" "$msg305" 300 300; then
                        if pacman -Si paru &>/dev/null; then
                            pkg_install paru || fatal "Failed to install paru"
                        else
                            call_script paru
                        fi
                    else
                        die "User cancelled installation of paru"
                    fi
                fi
                if ! paru --version >/dev/null 2>&1; then # handle broken paru compiled against different libs, fix #1196
                    info "$parumsg"
                    call_script paru || die "Failed to repair paru"
                    paru --version >/dev/null 2>&1 || die "Paru is still unusable after reinstalling it"
                fi
                # --sudoloop keeps a background `sudo -v` refresh running while
                # paru builds: a long compile can outlive the authorization,
                # and then paru's own `sudo pacman -U` at the end prompts on the
                # runner's terminal — which the background AppStream PTY has
                # nobody to answer, failing the whole job. The scoped sudo shim
                # routes paru's binary sudo calls through the polkit broker
                # (and falls back to a real sudo ticket when none is active).
                askpass
                _lt_priv_with_shim pacman_transaction paru -S -a --noconfirm --skipreview --sudoloop "${_paru_pkgs[@]}" || die "Failed to install $to_install_paru"
                [[ $_ignore_appends -eq 0 ]] && _append_transmap "pkg $to_install_paru"
                (( _bypass )) || runner_lock "package-transaction"
            fi
        fi
    elif is_ostree; then
        rpm_ostree_transaction sudo_ rpm-ostree install "${pkg_notfound[@]}" || fatal "Failed to install $to_install"
        [[ $_ignore_appends -eq 0 ]] && _append_transmap "pkg $to_install"
        # Perform ostree check if requested and packages were actually installed
        if [[ $_ostreecheck -eq 1 && ${#pkg_notfound[@]} -gt 0 ]]; then
            zenwrn "$msgostreepending"
            exit 100
        fi
    elif is_fedora || is_rhel; then
        # Non-fatal dnf mirror timeouts startle users; prefer the fastest
        # mirror unless fastestmirror was already configured.
        if ! grep -qiE '^[[:space:]]*fastestmirror[[:space:]]*=' /etc/dnf/dnf.conf; then
            prep_edit /etc/dnf/dnf.conf
            echo 'fastestmirror=True' | sudo_ tee -a /etc/dnf/dnf.conf >/dev/null
        fi
        if [[ $_allowerasing -eq 1 ]]; then
            dnf_transaction sudo_ dnf install -y --allowerasing "${pkg_notfound[@]}" || die "Failed to install $to_install"
        else
            dnf_transaction sudo_ dnf install -y "${pkg_notfound[@]}" || die "Failed to install $to_install"
        fi
        [[ $_ignore_appends -eq 0 ]] && _append_transmap "pkg $to_install"
    elif is_suse; then
        # -y/--no-confirm does not cover the third-party EULA prompt (e.g. the
        # openSUSE NVIDIA repo), whose default answer is 'no' and aborts the
        # whole transaction. --auto-agree-with-licenses answers exactly that
        # prompt and is documented as having no effect when no package asks
        # for license agreement.
        zypper_transaction sudo_ zypper in -y --auto-agree-with-licenses "${pkg_notfound[@]}" || fatal "Failed to install $to_install"
        [[ $_ignore_appends -eq 0 ]] && _append_transmap "pkg $to_install"
    elif is_solus; then
        eopkg_transaction sudo_ eopkg it -y "${pkg_notfound[@]}" || fatal "Failed to install $to_install"
        [[ $_ignore_appends -eq 0 ]] && _append_transmap "pkg $to_install"
    fi
    (( _bypass )) || runner_unlock
}

# Manjaro splits kernel headers into per-series packages (linux612-headers).
# DKMS needs the matching build tree, and pkg_install would otherwise route a
# missing package to AUR, so verify the sync DB and resulting tree explicitly.
manjaro_kernel_headers_install() {
    is_manjaro || return 0
    local kernel_release kernel_series headers_pkg
    kernel_release=$(uname -r)
    [[ -d "/usr/lib/modules/$kernel_release/build" ]] && return 0
    kernel_series=$(printf '%s\n' "$kernel_release" | cut -d. -f1,2 | tr -d '.')
    headers_pkg="linux${kernel_series}-headers"
    pacman -Si "$headers_pkg" >/dev/null 2>&1 ||
        die "No matching kernel headers package '$headers_pkg' for $kernel_release"
    pkg_install "$headers_pkg"
    [[ -d "/usr/lib/modules/$kernel_release/build" ]] ||
        die "Kernel headers for $kernel_release are still missing after installing $headers_pkg"
}

# List installed Freedesktop runtime-extension refs in a stable, registry-friendly form.
# Runtime extensions may exist for several branches at once, so callers can use
# snapshots of this list to record what a single Flatpak transaction actually added.
_flatpak_runtime_extension_refs() {
    local scope="$1"
    flatpak list "$scope" --runtime --columns=application,arch,branch 2>/dev/null | \
        awk '$1 ~ /^org\.freedesktop\.Platform\./ { print $1 "/" $2 "/" $3 }' | \
        sort -u
}

_flatpak_runtime_extension_delta() {
    local before_file="$1"
    local scope="$2"
    comm -13 "$before_file" <(_flatpak_runtime_extension_refs "$scope")
}

pkg_flat() {
    # --remote selects the Flatpak destination: "flathub" by default, or any
    # configured remote (FlatPark, a vendor hub, ...) given by name. Catalog
    # remotes are configured on the host before their AppStream apps appear;
    # LinuxToys' own bootstrap scripts own their session idempotency.
    local _skip_user=0
    local _next_remote=0 _next_scope=0 _explicit_scope=""
    local _remote="flathub"
    local -a _flatpak_args=()
    for arg in "$@"; do
        if [[ $_next_scope -eq 1 ]]; then
            [[ "$arg" == user || "$arg" == system ]] || die "$PKG_FLAT_INVALID_SCOPE"
            _explicit_scope="--$arg"
            _next_scope=0
            continue
        fi
        if [[ "$arg" == "--scope" ]]; then
            _next_scope=1
            continue
        fi
        if [[ $_next_remote -eq 1 ]]; then
            _remote="$arg"
            _next_remote=0
            continue
        fi
        if [[ "$arg" == "--skip-user" ]]; then
            _skip_user=1
        elif [[ "$arg" == "--remote" ]]; then
            _next_remote=1
        else
            _flatpak_args+=("$arg")
        fi
    done
    [[ $_next_remote -eq 0 && $_next_scope -eq 0 ]] || die "$PKG_FLAT_ARG_REQUIRES_VALUE"
    if [[ "$_remote" != "flathub" ]]; then
        [[ "$_remote" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]] \
            || die "pkg_flat: unsupported Flatpak remote: $_remote"
    fi

    if is_nixos && declare -F nix_ensure_flatpak >/dev/null 2>&1; then
        nix_ensure_flatpak || die "$PKG_FLAT_SETUP_REQUIRED"
    fi
    command -v flatpak >/dev/null 2>&1 || die "$PKG_FLAT_SETUP_REQUIRED"
    local flatpak_scope="--user"
    if [[ $_skip_user -eq 1 ]]; then
        flatpak_scope="--system"
    elif [[ "$_remote" == "flathub" ]]; then
        if flatpak remote-list --system 2>/dev/null | grep -q flathub && \
           ! flatpak remote-list --user 2>/dev/null | grep -q flathub; then
            flatpak_scope="--system"
        fi
    elif flatpak remote-list --system 2>/dev/null | grep -Fxq "$_remote" && \
         ! flatpak remote-list --user 2>/dev/null | grep -Fxq "$_remote"; then
        flatpak_scope="--system"
    fi

    [[ -z "$_explicit_scope" ]] || flatpak_scope="$_explicit_scope"
    local resolved_refs
    resolved_refs=$(python3 "$SCRIPT_DIR/app/architecture_cli.py" flatpak "$_remote" "${flatpak_scope#--}" "${_flatpak_args[@]}") || die "$PKG_FLAT_PREFLIGHT_FAILED"
    [[ -n "$resolved_refs" ]] || die "$PKG_FLAT_NO_REFS"
    mapfile -t _flatpak_args <<< "$resolved_refs"

    local -a _flatpak_normal=()
    local -a _flatpak_new=()
    local arg basename

    # Runtime extensions are transactional: install each requested ref separately
    # and register the exact branch(es) that appeared as a result of that transaction.
    for arg in "${_flatpak_args[@]}"; do
        basename="${arg%%/*}"
        if [[ "$basename" == org.freedesktop.Platform.* ]]; then
            local _runtime_before
            _runtime_before=$(mktemp)
            _flatpak_runtime_extension_refs "$flatpak_scope" > "$_runtime_before"

            if [[ "$flatpak_scope" == "--user" ]]; then
                flatpak install --or-update "$flatpak_scope" -y "$_remote" "$arg" || {
                    rm -f "$_runtime_before"
                    fatal "Failed to install flatpak package $arg"
                }
            else
                flatpak install --or-update "$flatpak_scope" -y "$_remote" "$arg" 2>/dev/null || {
                    sudo_ flatpak install --or-update "$flatpak_scope" -y "$_remote" "$arg"
                } || {
                    rm -f "$_runtime_before"
                    fatal "Failed to install flatpak package $arg"
                }
            fi

            local -a _runtime_new=()
            mapfile -t _runtime_new < <(_flatpak_runtime_extension_delta "$_runtime_before" "$flatpak_scope")
            rm -f "$_runtime_before"
            if [[ ${#_runtime_new[@]} -gt 0 ]]; then
                _append_transmap "flatpak $flatpak_scope ${_runtime_new[*]}"
            fi
        else
            _flatpak_normal+=("$arg")
            if ! flatpak info "$flatpak_scope" "$arg" &>/dev/null; then
                _flatpak_new+=("$arg")
            fi
        fi
    done

    # Keep the existing batched path for ordinary applications/runtimes.
    if [[ ${#_flatpak_normal[@]} -gt 0 ]]; then
        if [[ "$flatpak_scope" == "--user" ]]; then
            flatpak install --or-update "$flatpak_scope" -y "$_remote" "${_flatpak_normal[@]}" || \
                fatal "Failed to install flatpak packages ${_flatpak_normal[*]}"
        else
            flatpak install --or-update "$flatpak_scope" -y "$_remote" "${_flatpak_normal[@]}" 2>/dev/null || \
                { sudo_ flatpak install --or-update "$flatpak_scope" -y "$_remote" "${_flatpak_normal[@]}"; } || \
                fatal "Failed to install flatpak packages ${_flatpak_normal[*]}"
        fi

        for arg in "${_flatpak_normal[@]}"; do
            basename="${arg%%/*}"
            flatpak list "$flatpak_scope" --columns=application | grep -Fxq "$basename" || \
                fatal "Failed to install flatpak package $basename"
        done
        if [[ ${#_flatpak_new[@]} -gt 0 ]]; then
            _append_transmap "flatpak $flatpak_scope ${_flatpak_new[*]}"
        fi
    fi
}

pkg_flat_extension() {
    [[ $# -eq 2 ]] || die "$PKG_EXT_USAGE"
    local refs _ext_rc=0
    refs=$(python3 "$SCRIPT_DIR/app/architecture_cli.py" extension "$1" "$2") || _ext_rc=$?
    if (( _ext_rc == 3 )); then
        # Exceptional per-host case: no installed Flatpak application or
        # runtime can host the overlay, so it could never take effect. The
        # native tools (goverlay/mangohud, gamescope) keep working, so skip
        # the overlay instead of failing the whole surrounding entry.
        echo "$PKG_EXT_SKIPPED" >&2
        return 0
    fi
    (( _ext_rc == 0 )) || die "$PKG_EXT_UNAVAILABLE"
    [[ -n "$refs" ]] || die "$PKG_EXT_NO_REFS"
    local -a plan=()
    mapfile -t plan <<< "$refs"
    [[ ${#plan[@]} -ge 3 ]] || die "$PKG_EXT_INVALID_PLAN"
    pkg_flat --scope "${plan[0]}" --remote "${plan[1]}" "${plan[@]:2}"
}

# Snap requires a real host system. Keep this check centralized so Store,
# local-file, URL and release-asset installs cannot bypass it.
_snap_supported_host () {
    # GregOS (a Bazzite-based ostree image) ships Snap support despite being
    # ostree, so it is exempted from the ostree exclusion here as well.
    is_systemd && ! is_steamos || return 1
    if is_ostree && ! is_gregos; then
        return 1
    fi
    python3 "$SCRIPT_DIR/app/compat.py" --is-containerized >/dev/null 2>&1 && return 1
    return 0
}

# Install Snap packages and register only snaps newly added by this transaction.
pkg_snap () {
    _snap_supported_host || die "Snap packages are unsupported on this system"
    (( $# > 0 )) || return 0
    if ! command -v snap >/dev/null 2>&1; then
        call_script snap || die "Failed to install Snap support"
        command -v snap >/dev/null 2>&1 || die "Snap is unavailable after installing Snap support"
    fi
    _architecture_check snap "$@"

    local -a _snap_new=()
    local pak
    for pak in "$@"; do
        if snap list "$pak" >/dev/null 2>&1; then
            echo "Snap $pak already installed, skipping."
        else
            _snap_new+=("$pak")
        fi
    done
    (( ${#_snap_new[@]} > 0 )) || return 0

    askpass
    # Snap installs talk to the Snap store, never to the distro repositories;
    # the *external* lock keeps the runner bookkeeping without the mirror
    # preflight (a missing snapd is bootstrapped through pkg_install above,
    # which runs the preflight itself when a native transaction starts).
    runner_lock "package-transaction-external"
    sudo_ snap install "${_snap_new[@]}" || {
        runner_unlock
        die "Failed to install snap packages ${_snap_new[*]}"
    }
    runner_unlock

    for pak in "${_snap_new[@]}"; do
        snap list "$pak" >/dev/null 2>&1 || die "Failed to verify snap package $pak"
    done

    _append_transmap "snap ${_snap_new[*]}"
}
# Remove installed Snap packages. This helper intentionally does not append a
# transaction entry: the initial Snap backend only needs install transactions
# to be reversible, matching the existing Flatpak install transaction model.
# Revert an installed Snap to its previously installed revision. This does not
# append a transaction entry: the original install remains installed and its
# Action Registry transaction must stay intact.
pkg_snap_revert () {
    (( $# > 0 )) || return 0
    command -v snap >/dev/null 2>&1 || return 1

    local pak="$1"
    snap list "$pak" >/dev/null 2>&1 || return 1

    askpass
    runner_lock "package-removal"
    sudo_ snap revert "$pak" || {
        runner_unlock
        fatal "Failed to revert snap package $pak"
    }
    runner_unlock
}

_snap_installed_names () {
    command -v snap >/dev/null 2>&1 || return 0
    snap list 2>/dev/null | awk 'NR > 1 { print $1 }' | sort -u
}

pkg_snap_file () {
    (( $# > 0 )) || die "No Snap package files provided"
    _architecture_check files "$@"
    _snap_supported_host || die "Snap packages are unsupported on this system"

    if ! command -v snap >/dev/null 2>&1; then
        call_script snap || die "Failed to install Snap support"
        command -v snap >/dev/null 2>&1 || die "Snap is unavailable after installing Snap support"
    fi

    local before_file snap_file
    local -a new_snaps=()
    before_file=$(mktemp) || die "Failed to create Snap transaction snapshot"
    _snap_installed_names > "$before_file"

    askpass
    # Local snap files install through snapd (see pkg_snap): no distro
    # repository access, so the lock stays external to the mirror preflight.
    runner_lock "package-transaction-external"

    for snap_file in "$@"; do
        [[ -f "$snap_file" ]] || {
            rm -f "$before_file"
            runner_unlock
            die "Snap package file not found: $snap_file"
        }

        # Local snaps obtained outside the Store do not carry a Store assertion,
        # so snapd requires --dangerous. --classic is harmless for strict snaps
        # and is required when the package itself declares classic confinement.
        sudo_ snap install --dangerous --classic "$snap_file" || {
            rm -f "$before_file"
            runner_unlock
            die "Failed to install Snap package from file: $snap_file"
        }
    done

    runner_unlock

    mapfile -t new_snaps < <(comm -13 "$before_file" <(_snap_installed_names))
    rm -f "$before_file"

    if [[ ${#new_snaps[@]} -gt 0 ]]; then
        _append_transmap "snap ${new_snaps[*]}"
    fi
}

pkg_fromfile () {
    # Handle flags that should not be passed to native package managers.
    local _ostreecheck=0
    local _skip_user=0
    local _guest=0
    local arg
    local -a _filtered_args=()
    for arg in "$@"; do
        if [[ "$arg" == "--ostreecheck" ]]; then
            _ostreecheck=1
        elif [[ "$arg" == "--skip-user" ]]; then
            _skip_user=1
        elif [[ "$arg" == "--guest" ]]; then
            # Declares the package as legitimately embedding foreign-platform
            # binaries (VM guest assets, multi-platform prebuilds) that are
            # inert data on the Linux host; the preflight still requires
            # native package metadata and host-ISA payload evidence.
            _guest=1
        elif [[ -f "$arg" ]]; then
            # APT only recognises a local package when the argument carries a
            # path separator: a bare relative filename is read as a package
            # name and fails with "Unable to locate package <file>". Resolve
            # every existing file so all managers receive an unambiguous path.
            _filtered_args+=("$(realpath -- "$arg")")
        else
            _filtered_args+=("$arg")
        fi
    done

    # Use filtered args for the rest of the function
    set -- "${_filtered_args[@]}"

    # Validate every input before authenticating or installing any item in a batch.
    # An explicit --guest declaration validates directly; otherwise the package
    # preflight may still offer the consent route for foreign-platform binaries.
    if (( _guest )); then
        _architecture_check files --content-kind guest "$@"
    else
        _architecture_check_package_files "$@"
    fi

    # Snap files are handled by snapd rather than the host package manager.
    # Keep this outside the generic lock because installing Snap support may
    # itself execute a nested LinuxToys package transaction.
    if [[ "$1" == *.[Ss][Nn][Aa][Pp] ]]; then
        local snap_file
        for snap_file in "$@"; do
            [[ "$snap_file" == *.[Ss][Nn][Aa][Pp] ]] ||                 die "Cannot mix Snap and non-Snap files in one pkg_fromfile transaction"
        done
        pkg_snap_file "$@"
        return $?
    fi

    # Flatpak bundle files install from Flatpak's own remote through the
    # flatpak CLI, never from the distro repositories: ask for an external
    # transaction lock so the mirror preflight is skipped. Native package
    # files keep the generic preflight, and only they prompt for escalation
    # here.
    if [[ "$1" == *.flatpak || "$1" == *.flatpakref ]]; then
        runner_lock "package-transaction-external"
    else
        askpass
        runner_lock "package-transaction"
    fi

    if [[ "$1" == *.flatpak || "$1" == *.flatpakref ]]; then
        if ! command -v flatpak &>/dev/null || ! flatpak remote-list | grep -q flathub; then
            summon_helpers
            flatpak_in_lib
        fi
        local flatpak_file="$1"
        local flatpak_scope="--user"
        if [[ $_skip_user -eq 1 ]]; then
            flatpak_scope="--system"
        elif flatpak remote-list --system 2>/dev/null | grep -q flathub && \
             ! flatpak remote-list --user 2>/dev/null | grep -q flathub; then
            flatpak_scope="--system"
        fi

        # Runtime-extension bundles commonly share one application ID across many
        # runtime branches. Snapshot the exact installed refs for each transaction.
        local _is_runtime_extension=0
        local _runtime_before=""
        local _runtime_before_system=""
        if [[ "$(basename "$flatpak_file")" == org.freedesktop.Platform.* ]]; then
            _is_runtime_extension=1
            _runtime_before=$(mktemp)
            _flatpak_runtime_extension_refs "$flatpak_scope" > "$_runtime_before"
            # A user-scope failure may legitimately fall back to system. Capture that
            # scope before the first attempt as well so its delta remains attributable.
            if [[ "$flatpak_scope" != "--system" ]]; then
                _runtime_before_system=$(mktemp)
                _flatpak_runtime_extension_refs --system > "$_runtime_before_system"
            fi
        fi

        # --or-update makes an already-installed bundle a successful no-op/update
        # instead of treating it as a reason to escalate to a system installation.
        local _flatpak_stderr
        if ! _flatpak_stderr=$(flatpak install --or-update "$flatpak_scope" --noninteractive "$flatpak_file" 2>&1 >/dev/null); then
            # A genuine fallback needs sudo. Authenticate while terminal input is
            # unlocked, then restore the (external) transaction lock before
            # continuing: the operation is still a Flatpak bundle install.
            runner_unlock
            askpass
            runner_lock "package-transaction-external"
            _flatpak_stderr=$(
                sudo_ flatpak install --or-update --system --noninteractive "$flatpak_file" 2>&1 >/dev/null
            ) || {
                [[ -n "$_runtime_before" ]] && rm -f "$_runtime_before"
                [[ -n "$_runtime_before_system" ]] && rm -f "$_runtime_before_system"
                fatal "Failed to install flatpak from file: $flatpak_file due to: $_flatpak_stderr"
            }
            # The successful fallback changed the effective scope. Use the system
            # snapshot captured before either attempt so the delta stays exact.
            if [[ $_is_runtime_extension -eq 1 && "$flatpak_scope" != "--system" ]]; then
                rm -f "$_runtime_before"
                _runtime_before="$_runtime_before_system"
                _runtime_before_system=""
            fi
            flatpak_scope="--system"
        fi

        if [[ $_is_runtime_extension -eq 1 ]]; then
            local -a _runtime_new=()
            mapfile -t _runtime_new < <(_flatpak_runtime_extension_delta "$_runtime_before" "$flatpak_scope")
            rm -f "$_runtime_before"
            [[ -n "$_runtime_before_system" ]] && rm -f "$_runtime_before_system"
            if [[ ${#_runtime_new[@]} -gt 0 ]]; then
                _append_transmap "flatpak $flatpak_scope ${_runtime_new[*]}"
            fi
        else
            _append_transmap "pkg file $flatpak_file"
        fi
        runner_unlock
        return 0
    fi

    if is_debian || is_ubuntu; then
        # Retry lock collisions without bypassing APT dependency verification.
        if ! apt_transaction sudo_ apt-get install -y "${@}"; then
            fatal "Failed to install $*"
        fi
        _append_transmap "pkg file $*"
    elif { is_arch || is_cachy; } && ! is_manjaro; then
        # check for lock before installing local package
        pacman_lock_guard
        # The wrapper returns nonzero for an unlocked pacman failure, so the
        # PKGBUILD fallback below keeps working; only the lock collision is
        # absorbed into standby+retry.
        if pacman_transaction sudo_ pacman -U --noconfirm "${@}"; then
            _append_transmap "pkg file $*"
        else
            if [ -f PKGBUILD ]; then
                local pkgname=$(grep "^pkgname=" PKGBUILD | head -1 | cut -d'=' -f2 | tr -d "'\"")
                _lt_priv_with_shim makepkg -si || die "Failed to build and install package $pkgname"
                _append_transmap "pkg file $pkgname"
            else
                fatal "Failed to install package $*"
            fi
        fi
    elif is_manjaro; then
        pacman_lock_guard
        { pacman_transaction sudo_ pamac install --no-confirm "./${*}" && _append_transmap "pkg file $*"; } || fatal "Failed to install package $*"
    elif is_ostree; then
        rpm_ostree_transaction sudo_ rpm-ostree install "${@}" || fatal "Failed to install $*"
        _append_transmap "pkg file $*"
        # Perform ostree check if requested
        if [[ $_ostreecheck -eq 1 ]]; then
            zenwrn "$msgostreepending"
            exit 100
        fi
    elif is_fedora || is_rhel; then
        dnf_transaction sudo_ dnf install -y "${@}" || fatal "Failed to install $*"
        _append_transmap "pkg file $*"
    elif is_suse; then
        # Same EULA coverage as the pkg_install suse branch; local RPMs can
        # carry license agreements of their own.
        zypper_transaction sudo_ zypper in -y --auto-agree-with-licenses "${@}" || fatal "Failed to install $*"
        _append_transmap "pkg file $*"
    elif is_solus; then
        eopkg_transaction sudo_ eopkg it -y "${@}" || fatal "Failed to install $*"
        _append_transmap "pkg file $*"
    fi
    runner_unlock
}

pkg_tarball () {
    local _guest=0
    local -a _filtered_args=()
    local _arg
    for _arg in "$@"; do
        if [[ "$_arg" == "--guest" ]]; then
            # Declares the tarball as legitimately embedding foreign-platform
            # binaries (e.g. the pip-vendored Windows launchers inside a
            # bundled CPython) that are inert data on the Linux host; the
            # preflight still requires host-ISA payload evidence. The same
            # declaration pkg_fromfile --guest carries, already validated by
            # pkg_fromurl's batch preflight or given explicitly.
            _guest=1
        else
            _filtered_args+=("$_arg")
        fi
    done
    set -- "${_filtered_args[@]}"

    [[ $# -gt 0 ]] || die "No tarball files provided"

    # Avoid exposing a stale path if a later tarball operation fails before
    # completing successfully.
    unset LINUXTOYS_TARBALL_DIR

    local archive archive_name app_name apps_dir staging_dir source_path target_path
    local member normalized first_component common_root has_nested
    local -a members=()

    # An explicit --guest declaration validates directly; otherwise the
    # tarball preflight may still offer the consent route for
    # foreign-platform binaries.
    if (( _guest )); then
        _architecture_check files --content-kind guest "$@"
    else
        _architecture_check_package_files "$@"
    fi
    apps_dir="$HOME/.local/linuxtoys/apps"
    mkdir -p -- "$apps_dir" || die "Failed to create application directory: $apps_dir"

    for archive in "$@"; do
        [[ -f "$archive" ]] || die "Tarball file not found: $archive"

        archive="$(realpath -- "$archive")" || die "Failed to resolve tarball path: $archive"
        archive_name="$(basename -- "$archive")"

        case "$archive_name" in
            *.[Tt][Aa][Rr].[Gg][Zz])
                app_name="${archive_name:0:${#archive_name}-7}"
                ;;
            *.[Tt][Aa][Rr].[Xx][Zz])
                app_name="${archive_name:0:${#archive_name}-7}"
                ;;
            *)
                die "Unsupported tarball format: $archive_name"
                ;;
        esac

        [[ -n "$app_name" && "$app_name" != "." && "$app_name" != ".." ]] || \
            die "Could not derive application name from tarball: $archive_name"

        mapfile -t members < <(tar -tf "$archive") || \
            die "Failed to inspect tarball: $archive_name"
        [[ ${#members[@]} -gt 0 ]] || die "Tarball is empty: $archive_name"

        # Reject absolute paths and parent traversal before extracting.
        for member in "${members[@]}"; do
            normalized="${member#./}"
            [[ -n "$normalized" ]] || continue
            if [[ "$normalized" == /* || "$normalized" == ".." || \
                  "$normalized" == ../* || "$normalized" == */../* || \
                  "$normalized" == */.. ]]; then
                die "Unsafe path in tarball $archive_name: $member"
            fi
        done

        # If everything already lives below one top-level directory, preserve it
        # instead of adding another directory around it.
        common_root=""
        has_nested=0
        for member in "${members[@]}"; do
            normalized="${member#./}"
            normalized="${normalized%/}"
            [[ -n "$normalized" ]] || continue

            first_component="${normalized%%/*}"
            if [[ -z "$common_root" ]]; then
                common_root="$first_component"
            elif [[ "$first_component" != "$common_root" ]]; then
                common_root=""
                break
            fi

            [[ "$normalized" == */* ]] && has_nested=1
        done

        staging_dir=$(mktemp -d "$apps_dir/.tarball.XXXXXX") || \
            die "Failed to create tarball staging directory"

        tar --no-same-owner --no-same-permissions -xf "$archive" -C "$staging_dir" || {
            rm -rf -- "$staging_dir"
            die "Failed to extract tarball: $archive_name"
        }

        if [[ -n "$common_root" && $has_nested -eq 1 && -d "$staging_dir/$common_root" ]]; then
            app_name="$common_root"
            source_path="$staging_dir/$common_root"
        else
            source_path="$staging_dir"
        fi

        case "$app_name" in
            ''|.|..|*/*|*\\*)
                rm -rf -- "$staging_dir"
                die "Unsafe application directory name derived from tarball: $app_name"
                ;;
        esac

        target_path="$apps_dir/$app_name"

        # A rerun is an update: replace the previous tree completely so files
        # removed upstream do not linger after upgrading.
        rm -rf -- "$target_path" || {
            rm -rf -- "$staging_dir"
            die "Failed to replace previous application directory: $target_path"
        }

        if [[ "$source_path" == "$staging_dir" ]]; then
            mv -- "$staging_dir" "$target_path" || {
                rm -rf -- "$staging_dir"
                die "Failed to install tarball application: $app_name"
            }
        else
            mv -- "$source_path" "$target_path" || {
                rm -rf -- "$staging_dir"
                die "Failed to install tarball application: $app_name"
            }
            rm -rf -- "$staging_dir"
        fi

        # Expose the final installation directory to any post-install hook
        # running later in the same LinuxToys script.
        export LINUXTOYS_TARBALL_DIR="$target_path"

        _append_transmap "tarball $app_name"
    done
}

pkg_binary () {
    local _no_shortcut=0
    local -a binary_args=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --no-shortcut)
                _no_shortcut=1
                ;;
            --*)
                die "pkg_binary: unknown option: $1"
                ;;
            *)
                binary_args+=("$1")
                ;;
        esac
        shift
    done
    [ "${#binary_args[@]}" -eq 1 ] || die "Usage: pkg_binary [--no-shortcut] BINARY_FILE"

    # Avoid exposing a stale path if a later binary operation fails before
    # completing successfully.
    unset LINUXTOYS_BIN_DIR

    local binary="${binary_args[0]}"
    local app_name="${LINUXTOYS_APP_NAME:-}"
    local apps_dir="$HOME/.local/linuxtoys/apps"
    local target_dir target_file

    _architecture_check files "$binary"
    [ -f "$binary" ] || die "Binary file not found: $binary"
    [ -n "$app_name" ] || die "LinuxToys app name is unavailable"

    # The display name is also the single-binary installation directory name.
    # Reject path components rather than allowing app metadata to escape apps_dir.
    case "$app_name" in
        ''|.|..|*/*|*\\*) die "Unsafe LinuxToys app name for binary installation: $app_name" ;;
    esac

    binary=$(realpath -- "$binary") || die "Failed to resolve binary path: $binary"
    target_dir="$apps_dir/$app_name"
    target_file="$target_dir/$(basename -- "$binary")"

    mkdir -p -- "$apps_dir" || die "Failed to create application directory: $apps_dir"

    # Preserve update reversibility just like other filesystem operations.
    if [ -d "$target_dir" ]; then
        prep_dir_edit "$target_dir"
        rm -rf -- "$target_dir" || die "Failed to replace previous binary application directory: $target_dir"
        mkdir -p -- "$target_dir" || die "Failed to recreate binary application directory: $target_dir"
    else
        prep_dir "$target_dir"
    fi

    cp -- "$binary" "$target_file" || die "Failed to install binary: $binary"
    chmod +x -- "$target_file" || die "Failed to make binary executable: $target_file"

    # Expose the final installation directory to any post-install hook
    # running later in the same LinuxToys script.
    export LINUXTOYS_BIN_DIR="$target_dir"

    # CLI-only binaries can skip the desktop entry (repository listing field
    # "desktop-shortcut": false): the registered integration is then only the
    # app directory plus whatever the caller's post hook does.
    if [ "$_no_shortcut" -eq 0 ]; then
        desktop_shortcut "\"$target_file\""
    fi
}

pkg_fromurl () {
    [[ $# -gt 0 ]] || die "No package URLs provided"

    local _tarball=0 _binary=0 _skip_user=0 _no_shortcut=0 _guest=0 arg
    local -a urls=()
    for arg in "$@"; do
        case "$arg" in
            --tar|--tarball)
                _tarball=1
                ;;
            --bin|--binary)
                _binary=1
                ;;
            --no-shortcut)
                _no_shortcut=1
                ;;
            --skip-user)
                _skip_user=1
                ;;
            --guest)
                # Declares that the downloaded payload legitimately embeds
                # foreign-platform binaries as inert data (the same
                # declaration pkg_fromfile --guest and pkg_tarball --guest
                # carry). Applies to native package files and tarball
                # installs; single-binary installs keep their strict route.
                _guest=1
                ;;
            *)
                urls+=("$arg")
                ;;
        esac
    done
    [[ ${#urls[@]} -gt 0 ]] || die "No package URLs provided"
    [[ $_tarball -eq 0 || $_binary -eq 0 ]] || die "--tar and --bin cannot be used together"
    [[ $_binary -eq 0 || ${#urls[@]} -eq 1 ]] || die "pkg_fromurl --bin expects exactly one URL"
    [[ $_no_shortcut -eq 0 || $_binary -eq 1 ]] || die "--no-shortcut only applies to --bin installs"
    [[ $_guest -eq 0 || $_binary -eq 0 ]] || \
        die "--guest cannot be combined with --bin"

    local url filename download_dir package_dir package_file
    local effective_url content_disposition metadata_file temp_file
    local -a package_files=()

    prep_tmp_noram
    download_dir=$(mktemp -d ./pkg_fromurl.XXXXXX) || {
        die "Failed to create package download directory"
    }

    for url in "${urls[@]}"; do
        temp_file="$download_dir/${#package_files[@]}.download"
        metadata_file="$download_dir/${#package_files[@]}.metadata"

        curl -fL --retry 3 \
            --output "$temp_file" \
            --write-out '%{url_effective}\n%header{content-disposition}\n' \
            -- "$url" > "$metadata_file" || {
                rm -f -- "$temp_file" "$metadata_file"
                die "Failed to download package: $url"
            }

        effective_url=$(sed -n '1p' "$metadata_file")
        content_disposition=$(sed -n '2p' "$metadata_file")
        rm -f -- "$metadata_file"

        # Prefer a filename supplied explicitly by the server.
        filename=""
        if [[ "$content_disposition" =~ filename=\"([^\"]+)\" ]]; then
            filename="${BASH_REMATCH[1]}"
        elif [[ "$content_disposition" =~ filename=([^;\ ]+) ]]; then
            filename="${BASH_REMATCH[1]}"
        fi

        # Otherwise derive it from the final URL after redirects.
        if [[ -z "$filename" ]]; then
            filename="${effective_url%%[?#]*}"
            filename="${filename##*/}"
        fi

        # Fall back to the original URL if the redirect target also lacks a name.
        if [[ -z "$filename" || "$filename" == "." || "$filename" == ".." ]]; then
            filename="${url%%[?#]*}"
            filename="${filename##*/}"
        fi

        case "$filename" in
            ''|.|..|*/*|*\\*)
                rm -f -- "$temp_file"
                die "Package URL has no valid filename: $url"
                ;;
        esac

        if [[ $_tarball -eq 1 ]]; then
            case "$filename" in
                *.[Tt][Aa][Rr].[Gg][Zz]|*.[Tt][Aa][Rr].[Xx][Zz]) ;;
                *)
                    rm -f -- "$temp_file"
                    die "Tarball URL did not resolve to a .tar.gz or .tar.xz file: $url"
                    ;;
            esac
        fi

        # SteamOS must never hand a native package to pkg_fromfile. Explicit
        # --tar/--bin modes are user-level installs and are allowed; otherwise
        # the resolved download must be an AppImage or Flatpak file.
        if is_steamos && [[ $_tarball -eq 0 && $_binary -eq 0 ]]; then
            case "$filename" in
                *.[Aa][Pp][Pp][Ii][Mm][Aa][Gg][Ee]|*.[Ff][Ll][Aa][Tt][Pp][Aa][Kk]) ;;
                *)
                    rm -f -- "$temp_file"
                    die "SteamOS only supports AppImage, Flatpak, tarball, or single-binary installs from URLs: $filename"
                    ;;
            esac
        fi

        # Keep the server-provided basename intact. A per-download subdirectory
        # avoids collisions when more than one URL resolves to the same name.
        package_dir="$download_dir/${#package_files[@]}"
        mkdir -p -- "$package_dir" || die "Failed to prepare package download directory"
        package_file="$package_dir/$filename"

        mv -- "$temp_file" "$package_file" || {
            rm -f -- "$temp_file"
            die "Failed to prepare downloaded package: $filename"
        }

        package_files+=("$package_file")
    done

    # The whole download batch must be safe before its first install starts.
    # An explicit --guest declaration validates directly; otherwise the batch
    # preflight may still offer the consent route for foreign-platform
    # binaries, and the consented files carry --guest into pkg_fromfile so
    # its own revalidation runs the same declaration instead of asking again.
    if [[ $_guest -eq 1 ]]; then
        _architecture_check files --content-kind guest "${package_files[@]}"
    else
        _architecture_check_package_files "${package_files[@]}"
    fi

    for package_file in "${package_files[@]}"; do
        if [[ $_binary -eq 1 ]]; then
            if [[ $_no_shortcut -eq 1 ]]; then
                pkg_binary --no-shortcut "$package_file"
            else
                pkg_binary "$package_file"
            fi
            continue
        fi

        if [[ $_tarball -eq 1 ]]; then
            # The batch preflight above already judged these files: an
            # explicit --guest or a taken consent route (ARCH_PREFLIGHT_
            # GUEST) threads the guest declaration into pkg_tarball's own
            # revalidation instead of asking again; a clean native pass
            # re-preflights natively.
            if [[ $_guest -eq 1 || $ARCH_PREFLIGHT_GUEST -eq 1 ]]; then
                pkg_tarball --guest "$package_file"
            else
                pkg_tarball "$package_file"
            fi
            continue
        fi

        case "$package_file" in
            *.[Aa][Pp][Pp][Ii][Mm][Aa][Gg][Ee])
                pkg_appimage "$package_file"
                ;;
            *)
                local -a fromfile_flags=()
                if [[ $_skip_user -eq 1 ]]; then
                    fromfile_flags+=("--skip-user")
                fi
                if [[ $_guest -eq 1 ]]; then
                    fromfile_flags+=("--guest")
                fi
                pkg_fromfile "${fromfile_flags[@]}" "$package_file"
                ;;
        esac
    done
}

pkg_make () {
    [[ $# -gt 0 ]] || die "Usage: pkg_make [--command INSTALL_COMMAND] [--tar REPOSITORY_URL [ASSET_GLOB] | --url TARBALL_URL | --uninstall SOURCE_URL | REPOSITORY_URL]"

    unset LINUXTOYS_MAKE_DIR

    local mode="git" uninstall=0 source="" selector="" install_command="sudo make install"
    local arg
    local -a args=() build_dependencies=()

    # A custom command is kept as one argument and executed from the directory
    # containing the Makefile. The uninstall path derives the matching command
    # by replacing the install target with its uninstall counterpart.
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --command)
                shift
                [[ $# -gt 0 ]] || die "pkg_make --command requires an install command"
                install_command="$1"
                ;;
            --dependency)
                shift
                [[ $# -gt 0 ]] || die "pkg_make --dependency requires a package name"
                build_dependencies+=("$1")
                ;;
            *)
                args+=("$1")
                ;;
        esac
        shift
    done
    set -- "${args[@]}"
    [[ $# -gt 0 ]] || die "pkg_make requires a source"
    [[ -n "${install_command//[[:space:]]/}" ]] || die "pkg_make install command cannot be empty"

    # The make-build workaround (temporarily unlocking the image with
    # steamos-readonly to install build dependencies) is specific to SteamOS
    # proper. The true-immutables (dakota, gnomeos, kde-linux) share SteamOS's
    # install policy but have no supported make-build container workaround, so
    # they must never run pkg_make. This mirrors repo_parser._steamos_user_make,
    # which excludes those hosts from the SteamOS make path.
    if is_restricted_host; then
        die "Building from source (pkg_make) is unsupported on this system"
    fi

    case "$1" in
        --tar|--tarball)
            mode="release-tar"
            shift
            [[ $# -ge 1 && $# -le 2 ]] || die "Usage: pkg_make [--command INSTALL_COMMAND] --tar REPOSITORY_URL [ASSET_GLOB]"
            source="$1"
            selector="${2:-*}"
            ;;
        --url)
            mode="tar-url"
            shift
            [[ $# -eq 1 ]] || die "Usage: pkg_make [--command INSTALL_COMMAND] --url TARBALL_URL"
            source="$1"
            ;;
        --uninstall)
            uninstall=1
            shift
            [[ $# -eq 1 ]] || die "Usage: pkg_make [--command INSTALL_COMMAND] --uninstall SOURCE_URL"
            source="$1"
            case "${source%%[?#]*}" in
                *.tar.gz|*.tar.xz) mode="tar-url" ;;
                *) mode="git" ;;
            esac
            ;;
        *)
            [[ $# -eq 1 ]] || die "Usage: pkg_make [--command INSTALL_COMMAND] REPOSITORY_URL"
            source="$1"
            ;;
    esac

    # Release tarball selection deliberately reuses pkg_fromrelease so make
    # installs follow exactly the same stable-release, architecture and asset
    # selection rules as every other LinuxToys release install.
    if [[ "$mode" == "release-tar" ]]; then
        local -a release_make_args=(--make --make-command "$install_command")
        for arg in "${build_dependencies[@]}"; do
            release_make_args+=(--make-dependency "$arg")
        done
        pkg_fromrelease "${release_make_args[@]}" "$source" "$selector"
        return $?
    fi

    [[ "$source" == https://* ]] || die "pkg_make only accepts HTTPS sources"

    local workdir source_dir archive make_dir run_command="$install_command"
    local -a makefiles=()
    prep_tmp_noram
    workdir=$(mktemp -d ./pkg_make.XXXXXX) || die "Failed to create make build directory"

    if [[ "$mode" == "git" ]]; then
        command -v git >/dev/null 2>&1 || die "git is required for pkg_make repository installs"
        git clone --depth 1 -- "$source" "$workdir/source" || {
            rm -rf -- "$workdir"
            die "Failed to clone make source: $source"
        }
        source_dir="$workdir/source"
    else
        archive="$workdir/source.tar"
        curl -fL --retry 3 \
            --proto '=https' \
            --tlsv1.2 \
            --output "$archive" \
            -- "$source" || {
            rm -rf -- "$workdir"
            die "Failed to download make source: $source"
        }

        _architecture_check files --content-kind source "$archive"
        # Reject archive path traversal before extraction.
        local member normalized
        while IFS= read -r member; do
            normalized="${member#./}"
            [[ -n "$normalized" ]] || continue
            if [[ "$normalized" == /* || "$normalized" == ".." || \
                  "$normalized" == ../* || "$normalized" == */../* || \
                  "$normalized" == */.. ]]; then
                rm -rf -- "$workdir"
                die "Unsafe path in make tarball: $member"
            fi
        done < <(tar -tf "$archive") || {
            rm -rf -- "$workdir"
            die "Failed to inspect make tarball: $source"
        }

        source_dir="$workdir/source"
        mkdir -p -- "$source_dir" || die "Failed to create make extraction directory"
        tar --no-same-owner --no-same-permissions -xf "$archive" -C "$source_dir" || {
            rm -rf -- "$workdir"
            die "Failed to extract make tarball: $source"
        }
    fi

    _architecture_check tree --content-kind source "$source_dir"

    local user_level_make=0 steamos_readonly_toggled=0
    if [[ ! "$install_command" =~ (^|[[:space:];|&()])sudo([[:space:]]|$) ]]; then
        user_level_make=1
    fi

    if is_steamos && (( user_level_make )); then
        # User-level Make applications are SteamOS-compatible. Their declared
        # native dependencies are treated as build-only Arch packages. Temporarily
        # unlock the system image only while installing the build toolchain.
        local -a steamos_build_packages=(base-devel)
        if (( ! uninstall )); then
            steamos_build_packages+=("${build_dependencies[@]}")
        fi

                command -v steamos-readonly >/dev/null 2>&1 || \
            die "steamos-readonly is required for pkg_make on SteamOS"

        _architecture_check packages pacman "${steamos_build_packages[@]}"
        if steamos-readonly status 2>/dev/null | grep -qi 'enabled'; then
            sudo_ steamos-readonly disable || die "Failed to disable SteamOS read-only mode"
            steamos_readonly_toggled=1
        fi

        pacman_lock_guard
        if ! sudo_ pacman -S --needed --noconfirm "${steamos_build_packages[@]}"; then
            if (( steamos_readonly_toggled )); then
                sudo_ steamos-readonly enable || warn "Failed to restore SteamOS read-only mode after package installation failure"
            fi
            die "Failed to install SteamOS make build dependencies"
        fi

        if (( steamos_readonly_toggled )); then
            sudo_ steamos-readonly enable || die "Failed to restore SteamOS read-only mode"
            steamos_readonly_toggled=0
        fi
    else
        local -a required_build_packages=()
        command -v make >/dev/null 2>&1 || required_build_packages+=(make)
        if (( ! uninstall )); then
            required_build_packages+=("${build_dependencies[@]}")
        fi
        if (( ${#required_build_packages[@]} > 0 )); then
            pkg_install --ostreecheck --ignore-appends "${required_build_packages[@]}"
        fi
    fi

    # Prefer a top-level makefile. If there is none, accept exactly one makefile
    # in the fetched tree rather than guessing between unrelated subprojects.
    if [[ -f "$source_dir/Makefile" || -f "$source_dir/makefile" || -f "$source_dir/GNUmakefile" ]]; then
        make_dir="$source_dir"
    else
        mapfile -t makefiles < <(find "$source_dir" -type f \
            \( -iname 'Makefile' -o -iname 'GNUmakefile' \) -print 2>/dev/null)
        [[ ${#makefiles[@]} -gt 0 ]] || {
            rm -rf -- "$workdir"
            die "No Makefile found in make source: $source"
        }
        [[ ${#makefiles[@]} -eq 1 ]] || {
            rm -rf -- "$workdir"
            die "Multiple Makefiles found in make source; unable to choose safely"
        }
        make_dir="$(dirname -- "${makefiles[0]}")"
    fi

    export LINUXTOYS_MAKE_DIR="$make_dir"

    if (( uninstall )); then
        # Keep the install flow intact and only turn the Make install target into
        # its uninstall equivalent: install -> uninstall, install-user -> uninstall-user.
        run_command=$(python3 - "$install_command" <<'PY2'
import re
import sys

command = sys.argv[1]
updated, count = re.subn(r'(?<![A-Za-z0-9_])install(?=$|[-_]|[^A-Za-z0-9_])', 'uninstall', command, count=1)
if count != 1:
    sys.exit(1)
print(updated)
PY2
        ) || {
            rm -rf -- "$workdir"
            die "Unable to derive make uninstall command from: $install_command"
        }
    fi

    if (( ! uninstall )); then
        _lt_priv_with_shim make -C "$make_dir" || {
            die "Failed to build make source: $source"
        }
    fi

    # Only prompt for authentication when this flow actually invokes sudo.
    if [[ "$run_command" =~ (^|[[:space:];|&()])sudo([[:space:]]|$) ]]; then
        askpass
    fi
    # The make build and its install command never touch the distro package
    # database (build dependencies went through pkg_install above, which runs
    # the mirror preflight itself when a native transaction starts): keep the
    # runner bookkeeping on an external transaction lock.
    runner_lock "package-transaction-external"

    ( cd -- "$make_dir" && _lt_priv_with_shim bash -c "$run_command" ) || {
        runner_unlock
        rm -rf -- "$workdir"
        if (( uninstall )); then
            die "Failed to uninstall make source: $source"
        else
            die "Failed to install make source: $source"
        fi
    }

    if (( ! uninstall )); then
        local encoded_command
        encoded_command=$(printf '%s' "$install_command" | base64 -w 0) || die "Failed to encode make install command"
        _append_transmap "pkg make $source cmd64:$encoded_command"
    fi

    runner_unlock
}

pkg_fromrelease () {
    local _tarball=0 _binary=0 _make=0 _snap=0 _no_shortcut=0 _guest=0 arg make_command="sudo make install"
    local -a release_args=() make_dependencies=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --tar|--tarball)
                _tarball=1
                ;;
            --bin|--binary)
                _binary=1
                ;;
            --no-shortcut)
                _no_shortcut=1
                ;;
            --snap)
                _snap=1
                ;;
            --make)
                _make=1
                _tarball=1
                ;;
            --guest)
                # Declares the release's native package asset as legitimately
                # embedding foreign-platform binaries (the same declaration
                # pkg_fromfile --guest carries). Only the native package
                # route carries it; tarball/binary/snap/make modes keep
                # their strict routes.
                _guest=1
                ;;
            --make-command)
                shift
                [[ $# -gt 0 ]] || die "pkg_fromrelease --make-command requires a command"
                make_command="$1"
                ;;
            --make-dependency)
                shift
                [[ $# -gt 0 ]] || die "pkg_fromrelease --make-dependency requires a package name"
                make_dependencies+=("$1")
                ;;
            *)
                release_args+=("$1")
                ;;
        esac
        shift
    done
    set -- "${release_args[@]}"

    [[ $# -ge 1 && $# -le 2 ]] || die "Usage: pkg_fromrelease [--tar|--bin|--snap|--make] REPOSITORY_URL [ASSET_NAME_OR_GLOB]"
    [[ $_tarball -eq 0 || $_binary -eq 0 ]] || die "--tar and --bin cannot be used together"
    [[ $_snap -eq 0 || $_tarball -eq 0 ]] || die "--snap and --tar cannot be used together"
    [[ $_snap -eq 0 || $_binary -eq 0 ]] || die "--snap and --bin cannot be used together"
    [[ $_make -eq 0 || $_binary -eq 0 ]] || die "--make and --bin cannot be used together"
    [[ $_make -eq 0 || $_snap -eq 0 ]] || die "--make and --snap cannot be used together"
    [[ $_binary -eq 0 || $# -eq 2 ]] || die "pkg_fromrelease --bin requires the exact release asset name"
    [[ $_no_shortcut -eq 0 || $_binary -eq 1 ]] || die "--no-shortcut only applies to --bin installs"
    [[ $_guest -eq 0 || ( $_tarball -eq 0 && $_binary -eq 0 && $_snap -eq 0 && $_make -eq 0 ) ]] || \
        die "--guest cannot be combined with --tar, --bin, --snap or --make"

    local native_type="" package_url snap_release_allowed=0
    local -a release_selection
    if _snap_supported_host; then
        snap_release_allowed=1
    fi
    if [[ $_snap -eq 1 && $snap_release_allowed -ne 1 ]]; then
        die "Snap packages are unsupported on this system"
    fi
    if is_steamos; then
        native_type=""
    elif is_arch || is_cachy; then
        native_type=arch
    elif is_fedora || is_rhel || is_ostree; then
        native_type=rpm
    elif is_debian || is_ubuntu; then
        native_type=deb
    elif is_solus; then
        native_type=eopkg
    fi

    package_url=$(python3 - "$1" "${2:-*}" "$native_type" "$(python3 "$SCRIPT_DIR/app/architecture_cli.py" label host)" "$_tarball" "$_binary" "$_snap" "$snap_release_allowed" "$_make" <<'PY'
import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.environ["SCRIPT_DIR"])
# The same policy serves Python catalogs, Rust indexing and this shell path.
from app.architecture import select_asset, ArchitectureError
from app.release_lookup import ReleaseLookupError, latest_release


def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


repository, pattern, native, machine, tarball_mode, binary_mode, snap_mode, snap_allowed, source_mode = sys.argv[1:]
tarball_mode = tarball_mode == "1"
binary_mode = binary_mode == "1"
snap_mode = snap_mode == "1"
snap_allowed = snap_allowed == "1"
try:
    release = latest_release(repository)
except ReleaseLookupError as error:
    fail(str(error))
version = release.get("tag_name", "")
if not isinstance(version, str) or not version:
    fail("Latest release has no tag name")
pattern = pattern.replace("$APP_GIT_VERSION", version)

native_extensions = {"arch": (".pacman", ".pkg.tar.zst"), "rpm": (".rpm",),
                     "deb": (".deb",), "eopkg": (".eopkg",)}
if binary_mode:
    formats = None
elif tarball_mode:
    formats = [(".tar.gz", ".tar.xz")]
elif snap_mode:
    formats = [(".snap",)]
else:
    # Keep Snap as the lowest-priority automatically selected release format.
    # Existing preference remains AppImage > Flatpak > native package > Snap.
    formats = [
        (".appimage",),
        (".flatpak",),
        native_extensions.get(native, ()),
    ]
    if snap_allowed:
        formats.append((".snap",))
try:
    selected = select_asset(release["assets"], machine=machine, pattern=pattern,
                            formats=None if binary_mode else tuple(formats),
                            exact=binary_mode, source=source_mode == "1")
except ArchitectureError as error:
    fail(str(error))
selected_url = selected["browser_download_url"]
if urlsplit(selected_url).scheme != "https":
    fail("Selected release asset must use HTTPS")
print(f"Selected {selected['name']} from {version}", file=sys.stderr)
print(version)
print(selected_url)
PY
    ) || die "Failed to select a release package"

    mapfile -t release_selection <<< "$package_url"
    [[ ${#release_selection[@]} -eq 2 ]] || die "Failed to read release selection"
    export APP_GIT_VERSION="${release_selection[0]}"
    package_url="${release_selection[1]}"

    if [[ $_make -eq 1 ]]; then
        local -a make_args=(--command "$make_command")
        for arg in "${make_dependencies[@]}"; do
            make_args+=(--dependency "$arg")
        done
        pkg_make "${make_args[@]}" --url "$package_url"
    elif [[ $_binary -eq 1 ]]; then
        if [[ $_no_shortcut -eq 1 ]]; then
            pkg_fromurl --bin --no-shortcut "$package_url"
        else
            pkg_fromurl --bin "$package_url"
        fi
    elif [[ $_tarball -eq 1 ]]; then
        pkg_fromurl --tar "$package_url"
    elif [[ $_snap -eq 1 ]]; then
        pkg_fromurl "$package_url"
    else
        if [[ $_guest -eq 1 ]]; then
            pkg_fromurl --guest "$package_url"
        else
            pkg_fromurl "$package_url"
        fi
    fi

    # Repository-list release metadata is informational registry state. Record it
    # only after the selected asset was installed successfully.
    if [[ -n "${LINUXTOYS_REPO_APP_ID:-}" ]]; then
        _append_transmap "git-release ${LINUXTOYS_REPO_APP_ID} ${APP_GIT_VERSION} $1"
    fi
}

latest_release_version () {
    [[ $# -eq 1 ]] || { echo "Usage: latest_release_version REPOSITORY_URL" >&2; return 2; }

    python3 "$SCRIPT_DIR/app/release_lookup.py" "$1"
}

pkg_remove () {
    pkg_exists "$@"
    pkg_found+=("${_pkg_dpkg_incomplete[@]}")
    [[ ${#pkg_found[@]} -eq 0 ]] && return 0
    local to_remove="${pkg_found[*]}"

    # Manjaro uses pamac directly here; other native removals escalate.
    is_manjaro || askpass
    # Removals: the mirror preflight must not block or fail an offline-capable
    # uninstall, so runner_lock is asked for a removal lock instead.
    runner_lock "package-removal"

    if is_debian || is_ubuntu; then
        apt_transaction sudo_ apt-get remove -y --allow-unauthenticated "${pkg_found[@]}" \
            || fatal "Failed to remove packages: $to_remove"
    elif { is_arch || is_cachy; } && ! is_manjaro; then
        pacman_lock_guard
        pacman_transaction sudo_ pacman -Rsn --noconfirm "${pkg_found[@]}" \
            || fatal "Failed to remove packages: $to_remove"
    elif is_manjaro; then
        pacman_lock_guard
        _lt_priv_with_shim pacman_transaction pamac remove --no-confirm "${pkg_found[@]}" \
            || fatal "Failed to remove packages: $to_remove"
    elif is_ostree; then
        rpm_ostree_transaction sudo_ rpm-ostree uninstall "${pkg_found[@]}" \
            || fatal "Failed to remove packages: $to_remove"
    elif is_fedora || is_rhel; then
        # --noautoremove: a revert must only remove the packages it recorded.
        # dnf's default dependency cleanup (clean_requirements_on_remove) would
        # also strip dep-reasoned packages (hwdata/pciutils/etc.), which can
        # silently break host tooling the probes and other software rely on.
        dnf_transaction sudo_ dnf remove -y --noautoremove "${pkg_found[@]}" \
            || fatal "Failed to remove packages: $to_remove"
    elif is_suse; then
        zypper_transaction sudo_ zypper rm -y "${pkg_found[@]}" \
            || fatal "Failed to remove packages: $to_remove"
    elif is_solus; then
        eopkg_transaction sudo_ eopkg rmf -y "${pkg_found[@]}" \
            || fatal "Failed to remove packages: $to_remove"
    fi

    runner_unlock

    _append_transmap "pkg rm $to_remove"
}
pkg_rm () { pkg_remove "$@"; }

# Whether the Gear Lever Flatpak is installed in any usable scope.
_pkg_appimage_gearlever_installed () {
    command -v flatpak &>/dev/null || return 1
    flatpak info --user it.mijorus.gearlever &>/dev/null && return 0
    flatpak info --system it.mijorus.gearlever &>/dev/null && return 0
    flatpak list --app --columns=application 2>/dev/null | grep -Fxq it.mijorus.gearlever
}

# Strip benign sandbox plumbing noise from Gear Lever CLI output before it
# reaches the terminal viewer. Gear Lever runs as a Flatpak, and starting its
# sandbox can emit GLib/xdg-dbus-proxy warnings such as "** (process:1234):
# WARNING **: Error writing credentials to socket: Error sending message:
# Broken pipe" (an optional socket peer like the secret service or the
# accessibility bus being absent) plus "Gtk-Message:" module notes. None of it
# is actionable and it looks alarming to users; Gear Lever's own lines
# ("<path> was integrated successfully", "<path> was removed sucessfully",
# actionable errors) are kept verbatim.
#
# AppImages that carry no desktop entry at the archive root (Briar Desktop's
# pinpit build, for example) make Gear Lever's own _get_app_version() crash
# with an AttributeError on a None desktop entry. Gear Lever raises before
# copying anything, so the file is still installable through LinuxToys'
# fallback; its Python traceback is internal noise, not an installer failure.
# Drop the traceback frames and, for Gear Lever's "not integrated" reply to a
# LinuxToys-managed removal, the expected error line (the caller removes the
# file directly in that case).
_gearlever_filter_output () {
    awk '
    /^\*\* \([^)]+\): / { next }
    /^Gtk-Message: / { next }
    /^Error: AppImage not integrated$/ { next }
    /^Traceback \(most recent call last\):$/ { traceback = 1; next }
    traceback {
        # Native frames and copied source lines are indented; the exception
        # line itself is the first non-indented line and ends the block.
        if ($0 ~ /^[[:space:]]/ || $0 == "") { next }
        traceback = 0
        next
    }
    { print }
    ' || true
}

# Gear Lever's CLI confirms each integration by printing the final destination
# path ("<path> was integrated successfully"). Its integration folder is a user
# setting ("AppImage location"), so it does not have to be LinuxToys' managed
# ~/AppImages directory: the printed destinations are the ground truth for
# what was just installed. Prints one absolute path per line.
_pkg_appimage_gearlever_success_paths () {
    awk '
    / was integrated successfully$/ {
        sub(/ was integrated successfully$/, "")
        print
    }'
}

_pkg_appimage_gearlever_previous () {
    local app_name="${LINUXTOYS_APP_NAME:-}"
    [[ -n "$app_name" ]] || return 0

    local list_json list_path
    # Prefer the machine-readable output of newer Gear Lever builds (4.4+).
    # Desktop names carry a "(version)" or "(hash)" suffix from KEEP-update
    # naming, so match on the bare app name.
    list_path=""
    list_json=$(_lt_host_exec flatpak run it.mijorus.gearlever --list-installed --json 2>/dev/null)
    if [[ -n "$list_json" ]]; then
        list_path=$(printf '%s' "$list_json" | python3 -c '
import json, sys
app_name = sys.argv[1]
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
for app in data.get("installed", []):
    name = str(app.get("name") or "").split(" (", 1)[0].strip()
    path = str(app.get("path") or "")
    if name == app_name and path:
        print(path)
        break
' "$app_name")
    fi

    # Fallback: the legacy space-padded table where the absolute AppImage path
    # ends each record. Applies to builds without --json output.
    if [[ -z "$list_path" ]]; then
        _lt_host_exec flatpak run it.mijorus.gearlever --list-installed 2>/dev/null |
            awk -v target="$app_name" '
            {
                # Gear Lever ends each record with the absolute AppImage path.
                path = $NF

                # Everything preceding " (" at the beginning is the app name.
                line = $0
                sub(/[[:space:]]+\([^)]*\).*/, "", line)
                # Build-futureproofing: also cut the version/manager columns
                # when the record carries no "(version)" name suffix.
                sub(/[[:space:]]+\[.*/, "", line)

                if (line == target) {
                    print path
                    exit
                }
            }'
        return
    fi

    printf '%s\n' "$list_path"
}

# Resolve a previously integrated AppImage through Gear Lever's own listing.
# Gear Lever's integration folder is a user setting, so names recorded by
# LinuxToys may live anywhere inside $HOME and are not findable through
# ~/AppImages. Prints the absolute path of the listing record whose basename
# matches the given name, or nothing.
_pkg_appimage_gearlever_lookup () {
    local file_name="${1:?}"
    file_name="${file_name##*/}"
    [[ -n "$file_name" ]] || return 0

    local list_json
    list_json=$(_lt_host_exec flatpak run it.mijorus.gearlever --list-installed --json 2>/dev/null)
    if [[ -n "$list_json" ]]; then
        printf '%s' "$list_json" | python3 -c '
import json, os, sys
file_name = sys.argv[1].casefold()
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
for app in data.get("installed", []):
    path = str(app.get("path") or "")
    if os.path.basename(path).casefold() == file_name:
        print(path)
        break
' "$file_name"
        return
    fi

    # Legacy fallback: space-padded table with the absolute AppImage path as
    # the last field (builds without --json output).
    _lt_host_exec flatpak run it.mijorus.gearlever --list-installed 2>/dev/null |
        awk -v wanted="$file_name" '
        BEGIN { IGNORECASE = 1 }
        {
            path = $NF
            if (path == wanted) {
                print path
                exit
            }
        }'
}

# Paths of every AppImage Gear Lever currently lists. Used both to verify an
# integration that printed no usable confirmation line and to detect the
# destination Gear Lever chose. Prints one absolute path per line and returns
# nonzero only when Gear Lever cannot be queried at all: an empty installed
# list is a valid answer and must stay distinguishable from a failed query.
_pkg_appimage_gearlever_paths () {
    local list_json list_table
    list_json=$(_lt_host_exec flatpak run it.mijorus.gearlever --list-installed --json 2>/dev/null) || list_json=""
    if [[ -n "$list_json" ]]; then
        if printf '%s' "$list_json" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(3)
if not isinstance(data, dict) or "installed" not in data:
    sys.exit(3)
for app in data.get("installed", []):
    path = str(app.get("path") or "")
    if path:
        print(path)
'; then
            return 0
        fi
        # Older CLI builds accept --list-installed but print the legacy table
        # even when --json is present; fall through to the table parser.
    fi

    # Builds without --json output the legacy space-padded table whose last
    # field is the absolute AppImage path.
    list_table=$(_lt_host_exec flatpak run it.mijorus.gearlever --list-installed 2>/dev/null) || return 1
    printf '%s\n' "$list_table" | awk 'NF { print $NF }'
}

# Paths Gear Lever lists now that were not listed before one integration
# attempt. Comparing Gear Lever's own state avoids trusting a confirmation
# line whose wording may change (or a run that crashed after moving the file).
_pkg_appimage_gearlever_new_paths () {
    local before="${1:-}"
    comm -13 \
        <(printf '%s\n' "$before" | sed '/^[[:space:]]*$/d' | sort -u) \
        <(_pkg_appimage_gearlever_paths 2>/dev/null | sed '/^[[:space:]]*$/d' | sort -u) \
        2>/dev/null || true
}

# Staging root for AppImage inputs handed to Gear Lever. pkg_appimage receives
# a path inside the AppStream runner's TemporaryDirectory, which must survive
# the (potentially long) Gear Lever integration before it can complete.
# A private copy under the user's cache keeps the integration source stable,
# remains readable inside Gear Lever's Flatpak sandbox, and lets the LinuxToys
# fallback still run when Gear Lever rejects the file.
_pkg_appimage_staging_root () {
    printf '%s\n' "${XDG_CACHE_HOME:-$HOME/.cache}/linuxtoys/appimage-staging"
}

# Remove staging copies left behind by an interrupted run. Only directories
# older than a day are touched: another LinuxToys invocation may be using a
# fresh one right now.
_pkg_appimage_prune_staging () {
    local root
    root=$(_pkg_appimage_staging_root) || return 0
    [[ -d "$root" ]] || return 0
    find "$root" -mindepth 1 -maxdepth 1 -type d -mtime +1 \
        -exec rm -rf -- {} + 2>/dev/null || true
}

# Copy one input into a fresh staging directory and print that directory.
# The basename is preserved so registry records and the fallback integration
# keep working with the same filename.
_pkg_appimage_stage_file () {
    local source="${1:?}" root stage_dir staged_file
    root=$(_pkg_appimage_staging_root) || return 1
    mkdir -p -m 700 -- "$root" || return 1
    stage_dir=$(mktemp -d "$root/stage.XXXXXX") || return 1
    chmod 700 -- "$stage_dir" || { rm -rf -- "$stage_dir"; return 1; }
    staged_file="$stage_dir/${source##*/}"
    if ! cp -f -- "$source" "$staged_file" ||
       ! chmod +x -- "$staged_file"; then
        rm -rf -- "$stage_dir"
        return 1
    fi
    printf '%s\n' "$stage_dir"
}

_pkg_appimage_cleanup_staging () {
    local root dir
    root=$(_pkg_appimage_staging_root) || return 0
    for dir in "$@"; do
        [[ -n "$dir" && "$dir" == "$root/stage."* ]] || continue
        rm -rf -- "$dir"
    done
    return 0
}

_pkg_appimage_previous () {
    python3 - "${LINUXTOYS_SCRIPT_NAME:-}" <<'PY'
import os
import sys
from pathlib import Path

name = sys.argv[1]
registry = Path.home() / ".cache/linuxtoys/registry"
if not name or not registry.exists():
    sys.exit(0)
try:
    content = registry.read_text()
    for entry in reversed(content.split("---\n")):
        lines = entry.strip().splitlines()
        if not lines or "Script: " not in lines[0]:
            continue
        if lines[0].split("Script: ", 1)[1].strip() != name:
            continue
        installed = set()
        for line in lines[1:]:
            operation = line.strip()
            if not operation.startswith("- appimage "):
                continue
            filename = operation[len("- appimage "):]
            if filename.startswith("rm "):
                continue
            # The installation logger records one complete basename per line.
            if filename in (".", "..") or "/" in filename or "\x00" in filename:
                raise ValueError("Invalid AppImage filename in registry")
            path = Path.home() / "AppImages" / filename
            if path.is_symlink():
                raise ValueError("Refusing to replace a symlinked AppImage")
            if path.is_file():
                installed.add(filename)
        if len(installed) > 1:
            raise ValueError("Multiple installed AppImages in this script's record; cannot choose an update target")
        if installed:
            print(installed.pop())
        break
except (OSError, ValueError) as error:
    print(f"Cannot resolve previous AppImage: {error}", file=sys.stderr)
    sys.exit(1)
PY
}

# Record AppImage release metadata alongside an install so the system updater
# can track versions the same way it tracks git-release apps. The AppStream
# runner resolves a concrete release (id, tag, repository) before installing and
# passes it in via the LINUXTOYS_APPIMAGE_* variables (see
# library_loader.script_environment). Mirrors the 'git-release' operation
# written by pkg_fromrelease; only recorded after a successful install.
_pkg_appimage_release_record () {
    local app_id="${LINUXTOYS_APPIMAGE_ID:-}" version="${LINUXTOYS_APPIMAGE_VERSION:-}" repo="${LINUXTOYS_APPIMAGE_REPO:-}"
    [[ -n "$app_id" && -n "$repo" ]] || return 0
    [[ "$repo" =~ ^https://(github\.com|codeberg\.org|gitlab\.com)/[^/]+/[^/]+/?$ ]] || return 0
    _append_transmap "appimage-release $app_id ${version:-0} $repo"
}

# Refresh a previously installed AppImage to the latest upstream release.
# Mirrors how the git-release updater re-runs an app's install: this re-resolves
# the tracked repository's newest release, downloads it, and hands it to
# pkg_appimage (which swaps out the previous AppImage and records the new
# release). Requires the release metadata the AppStream runner resolved at
# install time to have been recorded (see _pkg_appimage_release_record).
# Usage: pkg_appimage_update APP_ID REPO CURRENT_VERSION
pkg_appimage_update () {
    [[ $# -eq 3 ]] || die "Usage: pkg_appimage_update APP_ID REPO CURRENT_VERSION"
    local app_id="$1" repo="$2" current_version="$3"
    local out_dir="" out_path="" new_version="" resolve_output=""
    local install_record="" script_name="" child_transmap="" status=0
    local LINUXTOYS_APPIMAGE_SCRIPT="" LINUXTOYS_APPIMAGE_INSTALLED=""

    # sysup opts out of the Action Registry, so recover the original app entry
    # from the appimage-release record. Its script name lets pkg_appimage find
    # and remove the previous AppImage and lets us persist the updated
    # transaction under the app's own identity instead of dropping it with sysup.
    if [[ -f "$SCRIPT_DIR/app/registry_utils.py" ]]; then
        if install_record=$(python3 "$SCRIPT_DIR/app/registry_utils.py" \
                --appimage-install "$app_id" 2>/dev/null); then
            eval "$install_record"
        fi
    fi
    script_name="${LINUXTOYS_APPIMAGE_SCRIPT:-}"
    [[ -n "$script_name" ]] || script_name="$app_id"

    out_dir=$(mktemp -d) || die "Failed to create AppImage update directory"
    # Resolve and download the latest release through the same catalog resolver
    # the installer uses. Passing the directory makes the resolver keep the
    # release asset's real filename (GenOffice-0.15.893.AppImage) so the
    # AppImage family matcher and desktop launcher keep tracking the app.
    resolve_output=$(python3 "$SCRIPT_DIR/app/appimage_catalog.py" \
        --resolve-for-update "$app_id" "$repo" "$out_dir") || {
        status=$?
        rm -rf "$out_dir"
        return "$status"
    }
    new_version="${resolve_output%%$'\n'*}"
    if [[ "$resolve_output" == *$'\n'* ]]; then
        out_path="${resolve_output#*$'\n'}"
        out_path="${out_path%%$'\n'*}"
    fi
    if [[ -z "$out_path" || ! -f "$out_path" ]]; then
        out_path=$(find "$out_dir" -maxdepth 1 -type f -iname '*.AppImage' \
            -print -quit 2>/dev/null || true)
    fi
    if [[ -z "$out_path" || ! -f "$out_path" ]]; then
        rm -rf "$out_dir"
        return 1
    fi

    # Isolate the app's transaction so it can be saved under the app's registry
    # name even when the caller (sysup) disables registry tracking.
    child_transmap=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-appimage-update.XXXXXX") || child_transmap=""
    (
        [[ -z "$child_transmap" ]] || export TRANSMAP_PATH="$child_transmap"
        export LINUXTOYS_SCRIPT_NAME="$script_name"
        export LINUXTOYS_APP_ID="$app_id"
        export LINUXTOYS_APP_NAME="$script_name"
        export LINUXTOYS_APP_DESCRIPTION=""
        export LINUXTOYS_APP_ICON="application-x-executable"
        export LINUXTOYS_APPIMAGE_ID="$app_id"
        export LINUXTOYS_APPIMAGE_VERSION="${new_version:-$current_version}"
        export LINUXTOYS_APPIMAGE_REPO="$repo"
        pkg_appimage "$out_path"
    ) || status=$?
    if [[ $status -eq 0 && -n "$child_transmap" && -s "$child_transmap" ]]; then
        if python3 "$SCRIPT_DIR/app/term_registry.py" save \
                "$script_name" "$child_transmap"; then
            _append_transmap "called $script_name"
        else
            status=1
        fi
    fi
    rm -f "$child_transmap" 2>/dev/null || true
    rm -rf "$out_dir"
    return $status
}

# Ensure a FUSE 2 runtime library exists before an AppImage install on
# Debian-family hosts. Preference order mirrors upstream naming across
# releases: an installed package short-circuits; then a candidate from the
# host's own repositories (libfuse2t64, the t64 rename used by current
# Debian/Ubuntu, then plain libfuse2); then, when the host repositories no
# longer publish FUSE 2 at all (Kali rolling removed src:fuse in April 2026
# and Debian testing dropped it likewise), the libfuse2t64 binary from the
# latest Debian stable suite is installed through the standard package-file
# route. Only a failure of every route refuses the install.
_pkg_appimage_ensure_fuse2 () {
    if dpkg -s libfuse2t64 >/dev/null 2>&1 || dpkg -s libfuse2 >/dev/null 2>&1; then
        :
    elif LC_ALL=C apt-cache policy libfuse2t64 | grep -Eq '^[[:space:]]*Candidate: [^ (]'; then
        pkg_install libfuse2t64
    elif LC_ALL=C apt-cache policy libfuse2 | grep -Eq '^[[:space:]]*Candidate: [^ (]'; then
        pkg_install libfuse2
    elif ! _pkg_debian_stable_fuse2; then
        die "$PKG_APPIMAGE_NO_FUSE_CANDIDATE"
    fi
}

# Install libfuse2t64 resolved from the latest Debian stable suite (the
# "stable" symlink follows each release) for the host's dpkg architecture.
# The pool directory accumulates every active suite's build and carries no
# suite information, so suite-correct resolution reads the stable Packages
# index first (it names the exact pool file the stable suite references) and
# only degrades to the newest pool entry when the index is unreachable.
# Installs through pkg_fromfile so the payload preflight, the apt
# transaction's dependency resolution against the host's own repositories and
# the transmap record all apply (reversal removes libfuse2t64 by name).
# Returns nonzero when nothing could be installed; the caller refuses.
# LINUXTOYS_DEBIAN_MIRROR overrides the archive base URL (test hook).
_pkg_debian_stable_fuse2 () {
    local _mirror="${LINUXTOYS_DEBIAN_MIRROR:-https://deb.debian.org/debian}"
    local _pkg_pool="pool/main/f/fuse"
    local _deb_arch _deb_rel="" _deb_file _deb_url _tmpdir _index
    _deb_arch=$(dpkg --print-architecture 2>/dev/null) || return 1

    if command -v xz >/dev/null 2>&1; then
        _index=$(mktemp) || return 1
        if curl -fL --retry 3 --connect-timeout 15 --output "$_index" -- \
            "$_mirror/dists/stable/main/binary-${_deb_arch}/Packages.xz" 2>/dev/null; then
            _deb_rel=$(xz -dc "$_index" 2>/dev/null | awk -v RS= \
                '$1 == "Package:" && $2 == "libfuse2t64" {
                     for (i = 3; i <= NF; i++) if ($i == "Filename:") { print $(i + 1); exit }
                 }') || _deb_rel=""
        fi
        rm -f "$_index"
    fi

    if [[ -n "$_deb_rel" ]]; then
        _deb_file="${_deb_rel##*/}"
        _deb_url="$_mirror/$_deb_rel"
    else
        # Sort the version component, not the whole filename: a version
        # suffix like "_amd64.deb" perturbs version comparison and would
        # rank 2.9.9-9 above 2.9.9-9+b2.
        _deb_file=$(curl -fsSL --retry 3 --connect-timeout 15 -- "$_mirror/$_pkg_pool/" 2>/dev/null |
            grep -oE 'libfuse2t64_[-A-Za-z0-9.~+:]+_'"${_deb_arch}"'\.deb' |
            sed -E 's/^libfuse2t64_([-A-Za-z0-9.~+:]+)_.*/\1/' |
            sort -uV | tail -n 1) || _deb_file=""
        [[ -n "$_deb_file" ]] || return 1
        _deb_file="libfuse2t64_${_deb_file}_${_deb_arch}.deb"
        _deb_url="$_mirror/$_pkg_pool/$_deb_file"
    fi

    _tmpdir=$(mktemp -d) || return 1
    if ! curl -fL --retry 3 --connect-timeout 15 --output "$_tmpdir/$_deb_file" -- "$_deb_url" 2>/dev/null; then
        rm -rf "$_tmpdir"
        return 1
    fi
    if [[ ! -s "$_tmpdir/$_deb_file" ]]; then
        rm -rf "$_tmpdir"
        return 1
    fi
    if ! pkg_fromfile "$_tmpdir/$_deb_file"; then
        rm -rf "$_tmpdir"
        return 1
    fi
    rm -rf "$_tmpdir"
    # Track the installed build for the system updater (informational
    # registry record, mirrors the git-release/appimage-release records).
    # dpkg-query is the ground truth: a filename can drop a version epoch.
    local _installed_version
    _installed_version=$(dpkg-query -W -f='${Version}' libfuse2t64 2>/dev/null) || _installed_version=""
    [[ -n "$_installed_version" ]] && _append_transmap "fuse2-deb $_installed_version $_deb_arch"
    return 0
}

# Print the current libfuse2t64 Version from the latest Debian stable suite
# for the host's dpkg architecture; fails when the suite index is unreachable
# or names no libfuse2t64 build. Reads the same suite index the install
# fallback resolves its pool file from.
_pkg_debian_stable_fuse2_version () {
    local _mirror="${LINUXTOYS_DEBIAN_MIRROR:-https://deb.debian.org/debian}"
    local _deb_arch _index _version=""
    _deb_arch=$(dpkg --print-architecture 2>/dev/null) || return 1
    command -v xz >/dev/null 2>&1 || return 1
    _index=$(mktemp) || return 1
    if curl -fL --retry 3 --connect-timeout 15 --output "$_index" -- \
        "$_mirror/dists/stable/main/binary-${_deb_arch}/Packages.xz" 2>/dev/null; then
        _version=$(xz -dc "$_index" 2>/dev/null | awk -v RS= \
            '$1 == "Package:" && $2 == "libfuse2t64" {
                 for (i = 3; i <= NF; i++) if ($i == "Version:") { print $(i + 1); exit }
             }') || _version=""
    fi
    rm -f "$_index"
    [[ -n "$_version" ]] || return 1
    printf '%s\n' "$_version"
}

# Refresh the Debian-stable FUSE 2 package-file install tracked by the
# fuse2-deb Action Registry record (written by _pkg_debian_stable_fuse2 at
# install time). The record is a provenance marker: only a package still
# installed by this route is considered, and the decision compares the stable
# suite's current version against the INSTALLED version with dpkg's own
# version ordering — a stale record never re-triggers an install and a
# locally newer build is never downgraded. Best-effort: failures are
# reported, never fatal (the system update continues).
fuse2_deb_update () {
    [[ -n "${FUSE2_DEB_VERSION:-}" ]] || return 0
    dpkg -s libfuse2t64 >/dev/null 2>&1 || return 0
    local _installed_version _latest_version
    _installed_version=$(dpkg-query -W -f='${Version}' libfuse2t64 2>/dev/null) || _installed_version=""
    [[ -n "$_installed_version" ]] || return 0
    _latest_version=$(_pkg_debian_stable_fuse2_version) || {
        warn "Failed to check FUSE 2 updates"
        return 0
    }
    if dpkg --compare-versions "$_latest_version" gt "$_installed_version"; then
        echo "Updating libfuse2t64: $_installed_version -> $_latest_version"
        ( _pkg_debian_stable_fuse2 ) || warn "Failed to update FUSE 2"
    fi
    return 0
}

# Integrate an AppImage desktop entry using metadata extracted from the file
# itself; when extraction is unavailable or unusable, use the catalog-backed
# desktop_shortcut. Args: absolute AppImage path, app id (empty -> basename),
# optional pre-created launcher path.
_pkg_appimage_launcher () {
    local appimage="${1:-}" safe_id="${2:-}"
    [[ -n "$appimage" && "$appimage" == /* ]] || return 1
    [[ -f "$SCRIPT_DIR/app/appimage_shortcut.py" ]] || return 1
    python3 "$SCRIPT_DIR/app/appimage_shortcut.py" create "$appimage" "$safe_id" 2>/dev/null
}

_pkg_appimage_desktop_shortcut () {
    local appimage="${1:-}"
    local safe_id="${2:-}"
    local launcher="${3:-}"
    [[ -n "$appimage" && "$appimage" == /* ]] || return 1

    safe_id="${safe_id,,}"
    [[ -n "$safe_id" ]] || safe_id="${appimage##*/}"
    safe_id=$(printf '%s' "$safe_id" | tr -cs 'a-z0-9._-' '-' | sed 's/^-*//; s/-*$//')
    [[ -n "$safe_id" ]] || safe_id="application"

    if [[ -z "$launcher" ]]; then
        launcher=$(_pkg_appimage_launcher "$appimage" "$safe_id") || launcher=""
    fi
    if [[ -z "$launcher" || ! -x "$launcher" ]]; then
        launcher=""
    fi

    local icon_dir="$HOME/.local/share/linuxtoys/icons/$safe_id"
    mkdir -p -- "$icon_dir" || return 1

    local meta_file="" meta_desktop=""
    local key value
    if [[ -f "$SCRIPT_DIR/app/appimage_integration.py" ]]; then
        meta_file=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-appimage-meta.XXXXXX" 2>/dev/null) || meta_file=""
        if [[ -n "$meta_file" ]] && python3 "$SCRIPT_DIR/app/appimage_integration.py" \
                extract "$appimage" "$icon_dir" > "$meta_file" 2>/dev/null; then
            while IFS= read -r -d '' key && IFS= read -r -d '' value; do
                case "$key" in
                    desktop_path) meta_desktop="$value" ;;
                esac
            done < "$meta_file"
        else
            meta_desktop=""
        fi
    fi
    if [[ -n "$meta_file" ]]; then
        rm -f -- "$meta_file" 2>/dev/null || true
    fi

    local desktop_file="$HOME/.local/share/applications/linuxtoys-${safe_id}.desktop"
    local desktop_tmp="" installed=0
    if [[ -n "$meta_desktop" && -r "$meta_desktop" ]] &&
        mkdir -p -- "$HOME/.local/share/applications" 2>/dev/null; then
        desktop_tmp="${desktop_file%.desktop}.tmp.$$.desktop"
        if cp -f -- "$meta_desktop" "$desktop_tmp" 2>/dev/null &&
            chmod 0644 -- "$desktop_tmp" 2>/dev/null; then
            if [[ -n "$launcher" ]] &&
                ! python3 "$SCRIPT_DIR/app/appimage_shortcut.py" \
                    rewrite-desktop "$desktop_tmp" "$appimage" "$launcher" >/dev/null 2>&1; then
                # Leave the direct AppImage path if the extracted entry could not
                # be rewritten; desktop-file-validate below decides acceptance.
                true
            fi
        fi
        if [[ -f "$desktop_tmp" ]] &&
            { ! command -v desktop-file-validate >/dev/null 2>&1 ||
              desktop-file-validate "$desktop_tmp" >/dev/null 2>&1; }; then
            mv -f -- "$desktop_tmp" "$desktop_file" && installed=1
        else
            printf "W: Extracted desktop entry for '%s' is invalid; using LinuxToys metadata.\n" \
                "${appimage##*/}" >&2
        fi
    fi
    if [[ -n "$desktop_tmp" ]]; then
        rm -f -- "$desktop_tmp" 2>/dev/null || true
    fi

    if [[ $installed -eq 1 ]]; then
        if command -v update-desktop-database >/dev/null 2>&1; then
            update-desktop-database "$HOME/.local/share/applications" >/dev/null 2>&1 || true
        fi
        return 0
    fi

    # Legacy path: catalog-supplied name/description/icon, including remote
    # icon downloads. desktop_shortcut requires a non-empty app identity.
    if [[ -n "$launcher" ]]; then
        ( export LINUXTOYS_APP_ID="${LINUXTOYS_APP_ID:-$safe_id}"
          desktop_shortcut --class "${appimage##*/}" "\"$launcher\"" )
    elif [[ -n "${LINUXTOYS_APP_ID:-}" ]]; then
        desktop_shortcut "\"$appimage\""
    else
        ( export LINUXTOYS_APP_ID="$safe_id"; desktop_shortcut "\"$appimage\"" )
    fi
}

pkg_appimage () {
    [[ $# -gt 0 ]] || die "No AppImage files provided"
    _architecture_check files "$@"
    if is_nixos; then
        # NixOS runs AppImages through appimage-run via a binfmt registration.
        # Enable it once in the managed system module before integrating the
        # AppImage, so direct execution from the desktop entry and PATH link
        # behaves like every other host.
        declare -F nix_ensure_appimage >/dev/null || die "NixOS AppImage support is unavailable"
        nix_ensure_appimage || die "AppImage support could not be enabled on this NixOS system"
    fi
    # update handling
    local appimage_input previous_appimage
    local -a appimage_inputs=()
    # Integration helpers may change directories; resolve inputs before that.
    for appimage_input in "$@"; do
        [[ -f "$appimage_input" ]] || die "AppImage file not found: $appimage_input"
        appimage_input="$(realpath -- "$appimage_input")" || die "Failed to resolve AppImage path: $appimage_input"
        chmod +x -- "$appimage_input" || die "Failed to make AppImage executable: $appimage_input"
        appimage_inputs+=("$appimage_input")
    done
    set -- "${appimage_inputs[@]}"
    previous_appimage=$(_pkg_appimage_previous) || die "Failed to identify installed AppImage"
    # No LinuxToys-owned copy: ask an already-installed Gear Lever about a
    # previous installation (its CLI cannot be queried when it is absent).
    if [[ -z "$previous_appimage" && -n "${LINUXTOYS_APP_NAME:-}" ]] &&
        is_systemd && _pkg_appimage_gearlever_installed; then
        local gearlever_path
        gearlever_path=$(_pkg_appimage_gearlever_previous) || die "Failed to query Gear Lever AppImages"
        if [[ -n "$gearlever_path" ]]; then
            # Gear Lever's integration folder is a user setting; any absolute
            # path it lists is a real previous installation. The file is
            # tracked by its name: pkg_appimage_rm resolves it from desktop
            # entries or, failing that, Gear Lever's listing.
            case "$gearlever_path" in
                /*) previous_appimage="${gearlever_path##*/}" ;;
                *) die "Gear Lever returned an unexpected AppImage path: $gearlever_path" ;;
            esac
        fi
    fi

    { { is_ubuntu || is_debian; } && ! is_nixos; } && _pkg_appimage_ensure_fuse2
    { is_fedora || is_ostree || is_rhel; } && {
        pkg_exists fuse
        [[ ! ${#pkg_notfound[@]} -eq 0 ]] && {
            pkg_install --ostreecheck fuse;
        }
    }
    { is_arch || is_cachy || is_solus; } && {
        # The FUSE 2 package is named "fuse2" on Arch-family and Solus (there
        # is no repository package literally named "fuse"), so probe the name
        # that the fallback below would install.
        pkg_exists fuse2
        [[ ! ${#pkg_notfound[@]} -eq 0 ]] && {
            pkg_install fuse2;
        }
    }
    # Use Gear Lever only when already installed; never install it
    # automatically. Otherwise LinuxToys integrates the AppImage itself.
    local _native_gearlever=0
    if is_systemd && _pkg_appimage_gearlever_installed; then
        _native_gearlever=1
    fi
    if [[ -n "$previous_appimage" ]]; then
        [[ $# -eq 1 ]] || die "Cannot map multiple new AppImages to one installed AppImage"
        [[ "$1" != "$(realpath -- "$HOME/AppImages/$previous_appimage")" ]] || die "Update input is the installed AppImage itself"
    fi

    # Stage the inputs before handing them to an already-installed Gear Lever.
    # The AppStream runner owns the downloaded file through a
    # TemporaryDirectory; if it disappears while Gear Lever is integrating a
    # large file, the staged copy keeps the path valid and the LinuxToys
    # fallback still has a file to copy. Staged copies are removed at the end
    # of this function (or by the prune above after an interruption).
    local -a _staged_inputs=() _stage_dirs=()
    local _stage_dir
    if is_systemd && [[ $_native_gearlever -eq 1 ]]; then
        _pkg_appimage_prune_staging
        for appimage_file in "$@"; do
            if _stage_dir=$(_pkg_appimage_stage_file "$appimage_file"); then
                _stage_dirs+=("$_stage_dir")
                _staged_inputs+=("$_stage_dir/${appimage_file##*/}")
            else
                # Plain message, not warn: this runs inside background AppStream
                # jobs where a warning dialog would block the queue.
                printf "W: Could not stage '%s' for Gear Lever; using the downloaded file directly.\n" \
                    "${appimage_file##*/}" >&2
                _staged_inputs+=("$appimage_file")
            fi
        done
        set -- "${_staged_inputs[@]}"
    fi

    if [[ -n "$previous_appimage" ]]; then
        pkg_appimage_rm --skip-appends "$previous_appimage" || {
            _pkg_appimage_cleanup_staging "${_stage_dirs[@]}"
            die "Failed to remove previous AppImage: $previous_appimage"
        }
    fi

    prep_dir "$HOME/AppImages"

    # Inputs Gear Lever did NOT carry to completion. Base the list on every
    # input so non-systemd systems (which never enter the Gear Lever block)
    # reach the LinuxToys fallback below unchanged; the systemd block resets
    # and refills it per file.
    local -a _fallback_files=("$@") _integrated_names=()
    local appimage_name appimage_file _file_output _gearlever_dest _integrated_from_file _dedup_name
    local _gearlever_before _gearlever_listing_ok _integration_failed=0
    local output=""

    # Prefer Gear Lever on systemd systems only when it is already installed;
    # never install it automatically. If it cannot integrate an otherwise valid
    # AppImage, LinuxToys' own integration below handles the file instead.
    if is_systemd && [[ $_native_gearlever -eq 1 ]]; then
        _fallback_files=()
        # Gear Lever's CLI dispatch (Cli.from_options) only recognizes an
        # option passed as the FIRST argument: `--yes --integrate FILE`
        # leaves argv[1]="--yes", matches no CLI option, and launches the GTK
        # GUI instead — a silent no-op behind a success-looking exit status.
        # The invoked option must come first, with --yes (supported since
        # Gear Lever 4.x CLI, including Flathub 4.6.2) after it to skip the
        # interactive prompts. --integrate also accepts exactly ONE file per
        # invocation, so loop over the inputs. Keep the piped "y" as a belt
        # for older CLI builds without --yes: an unknown dash-flag is simply
        # ignored while scanning for the file argument, and a prompt crash
        # turns into a nonzero exit that reaches the fallback below instead
        # of dropping the file.
        for appimage_file in "$@"; do
            _gearlever_listing_ok=0
            _gearlever_before=""
            if _gearlever_before=$(_pkg_appimage_gearlever_paths); then
                _gearlever_listing_ok=1
            else
                _gearlever_before=""
            fi
            _file_output=""
            _file_output=$(echo "y" | _lt_host_exec flatpak run it.mijorus.gearlever --integrate --yes "$appimage_file" 2>&1) || true
            output+="$(printf '%s\n' "$_file_output" | _gearlever_filter_output)"$'\n'

            # Gear Lever refuses to integrate a byte-identical copy (it prints
            # "This AppImage is already integrated" and leaves the input file
            # where it is). The app is installed and menu-integrated already;
            # record it for the registry instead of re-integrating a duplicate
            # through the fallback below.
            if [[ "$_file_output" == *"This AppImage is already integrated"* && -f "$appimage_file" ]]; then
                _gearlever_dest=$(_pkg_appimage_gearlever_previous) || true
                if [[ -n "$_gearlever_dest" ]]; then
                    _append_transmap "appimage ${_gearlever_dest##*/}"
                fi
                continue
            fi

            # Gear Lever's CLI confirms each integration by printing the final
            # destination path. Its integration folder is a user setting
            # (gschema default ~/AppImages, but any configured folder — e.g.
            # ~/Appimages — can receive the file, and the input is deleted
            # afterwards), so LinuxToys cannot assume a folder: verify the
            # printed destination exists and record its basename.
            _integrated_from_file=0
            while IFS= read -r _gearlever_dest; do
                if [[ -n "$_gearlever_dest" && -f "$_gearlever_dest" ]]; then
                    _integrated_names+=("${_gearlever_dest##*/}")
                    _integrated_from_file=1
                fi
            done < <(_pkg_appimage_gearlever_success_paths <<< "$_file_output")

            # The printed confirmation is the primary proof. When a build
            # prints no usable line (changed wording, or a crash after moving
            # the file) fall back to Gear Lever's own installed listing: only a
            # path it lists now, that was not listed before this invocation,
            # proves the integration.
            if [[ $_integrated_from_file -eq 0 && $_gearlever_listing_ok -eq 1 ]]; then
                while IFS= read -r _gearlever_dest; do
                    if [[ -n "$_gearlever_dest" && -f "$_gearlever_dest" ]]; then
                        _integrated_names+=("${_gearlever_dest##*/}")
                        _integrated_from_file=1
                    fi
                done < <(_pkg_appimage_gearlever_new_paths "$_gearlever_before")
            fi

            # Still unproven: try the previous-integration lookups (an update
            # replaces the existing entry instead of adding a new one, so the
            # listing diff can legitimately be empty).
            if [[ $_integrated_from_file -eq 0 ]]; then
                _gearlever_dest=$(_pkg_appimage_gearlever_lookup "${appimage_file##*/}") || true
                if [[ -z "$_gearlever_dest" ]]; then
                    _gearlever_dest=$(_pkg_appimage_gearlever_previous) || true
                fi
                if [[ -n "$_gearlever_dest" && -f "$_gearlever_dest" ]]; then
                    _integrated_names+=("${_gearlever_dest##*/}")
                    _integrated_from_file=1
                fi
            fi
            [[ $_integrated_from_file -eq 1 ]] && continue

            if [[ ! -f "$appimage_file" ]]; then
                # The input vanished without a verifiable destination. Never
                # assume success from this alone: Gear Lever prints
                # "Error: please specify a valid AppImage file" (and exits
                # nonzero) when it cannot read a path, and recording an
                # installation that does not exist would leave the registry
                # pointing at a phantom file. Fail the job so the user can
                # retry instead of reporting a false success. A plain stderr
                # line keeps a background AppStream job from blocking on a
                # warning dialog; the runner shows the failure itself.
                printf "Gear Lever did not produce a verifiable integration for '%s', and the file is no longer available. Please retry the installation.\n" \
                    "${appimage_file##*/}" >&2
                _integration_failed=1
                continue
            fi
            # Exit status cannot prove integration: Gear Lever's CLI fails
            # open (unknown flags, refused input, prompt EOF) and can exit 0
            # without touching anything, so an input whose run left no
            # verifiable destination stays queued for the fallback below.
            _fallback_files+=("$appimage_file")
        done
        # Only entries Gear Lever PROVED installed get a registry record;
        # naming beyond Gear Lever's printed destinations would be guessing.
        if [[ ${#_integrated_names[@]} -gt 0 ]]; then
            # Surface Gear Lever's own confirmation lines (e.g. "<path>
            # was integrated successfully") in the terminal viewer.
            [[ -n "${output//[[:space:]]/}" ]] && echo "$output"
            while read -r _dedup_name; do
                [[ -n "$_dedup_name" ]] && _append_transmap "appimage $_dedup_name"
            done < <(printf '%s\n' "${_integrated_names[@]}" | sort -u)
            _pkg_appimage_release_record
        fi
        if [[ ${#_fallback_files[@]} -gt 0 ]]; then
            if [[ ${#_integrated_names[@]} -eq 0 ]]; then
                # No input verified: recording entries now would leave the
                # registry pointing at files that were never installed, so
                # hand the still-present inputs to LinuxToys' own
                # integration below instead.
                [[ -n "${output//[[:space:]]/}" ]] && echo "$output"
                # The fallback is a normal integration path, not an error:
                # print a plain note instead of a warning dialog, which would
                # block a background AppStream job and alarm the user.
                echo "Gear Lever could not integrate this AppImage; using LinuxToys integration."
            fi
        elif [[ ${#_integrated_names[@]} -eq 0 ]]; then
            # No input was verified. Surface Gear Lever's own output (e.g. its
            # "please specify a valid AppImage file" error) and fail when a
            # file vanished without proof instead of reporting a false
            # success; the caller must know the app was not installed.
            [[ -n "${output//[[:space:]]/}" ]] && echo "$output"
            _pkg_appimage_cleanup_staging "${_stage_dirs[@]}"
            [[ $_integration_failed -eq 0 ]] || return 1
            return 0
        else
            # Every input verified through Gear Lever: already echoed once.
            _pkg_appimage_cleanup_staging "${_stage_dirs[@]}"
            [[ $_integration_failed -eq 0 ]] || return 1
            return 0
        fi
    fi

    # Minimal fallback/non-systemd integration. Prefer embedded AppImage
    # metadata (desktop entry and icon); when extraction is unavailable, use
    # the catalog-supplied name, description and icon through desktop_shortcut.
    set -- "${_fallback_files[@]}"
    for appimage_file in "$@"; do
        [[ -f "$appimage_file" ]] || fatal "AppImage file not found: $appimage_file"

        local appimage_basename target_appimage appimage_launcher
        appimage_basename="$(basename -- "$appimage_file")"
        target_appimage="$HOME/AppImages/$appimage_basename"

        prep_create "$target_appimage"
        cp -f -- "$appimage_file" "$target_appimage" || fatal "Failed to copy AppImage: $appimage_basename"
        chmod +x -- "$target_appimage" || fatal "Failed to make AppImage executable: $appimage_basename"

        # The launcher resolves a newer versioned filename after the app
        # self-updates; fall back to the AppImage itself when unavailable.
        appimage_launcher=$(_pkg_appimage_launcher "$target_appimage" "${LINUXTOYS_APP_ID:-}") || appimage_launcher=""
        path_link --useappid "${appimage_launcher:-$target_appimage}"
        _pkg_appimage_desktop_shortcut "$target_appimage" "${LINUXTOYS_APP_ID:-}" "$appimage_launcher"
        _append_transmap "appimage $appimage_basename"
    done

    # Persist the resolved release identity for version tracking (best-effort).
    _pkg_appimage_release_record
    _pkg_appimage_cleanup_staging "${_stage_dirs[@]}"
    # A mixed batch can integrate some files through Gear Lever and still lose
    # another one without proof; the job must not report overall success then.
    [[ $_integration_failed -eq 0 ]] || return 1
}

# Remove the launch artifacts tied to one AppImage target: PATH links in
# ~/.local/bin bound to the AppImage path and desktop entries whose Exec
# references it (both the LinuxToys fallback integration's linuxtoys-<id>.desktop
# and Gear Lever-managed entries), plus icons LinuxToys persisted for that entry.
# Best effort and safe to call for targets that were already removed: a removal
# must never leave a dead launcher behind, and a skip here would keep the
# fallback integration's menu entry alive for an AppImage that no longer exists.
_pkg_appimage_cleanup_artifacts () {
    local appimage_file="${1:-}"
    [[ -n "$appimage_file" ]] || return 0
    appimage_file="${appimage_file##*/}"
    local target_path="$HOME/AppImages/$appimage_file"

    local -a _launchers=() _launcher_paths=()
    if [[ -f "$SCRIPT_DIR/app/appimage_shortcut.py" ]]; then
        local _launcher_line
        while IFS= read -r _launcher_line; do
            [[ -n "$_launcher_line" ]] || continue
            _launchers+=("$_launcher_line")
            _launcher_paths+=("$(readlink -f -- "$_launcher_line" 2>/dev/null || printf '%s' "$_launcher_line")")
        done < <(python3 "$SCRIPT_DIR/app/appimage_shortcut.py" find-launchers "$target_path" 2>/dev/null || true)
    fi

    # PATH links point at the AppImage or its LinuxToys launcher.
    if [[ -d "$HOME/.local/bin" ]]; then
        local link_path link_target
        for link_path in "$HOME/.local/bin"/*; do
            [[ -L "$link_path" ]] || continue
            link_target=$(readlink -f -- "$link_path" 2>/dev/null) || continue
            if [[ "$link_target" == "$target_path" ]]; then
                rm -f -- "$link_path" 2>/dev/null || true
                continue
            fi
            local _launcher_hit=0 _launcher_path
            for _launcher_path in "${_launcher_paths[@]}"; do
                if [[ "$link_target" == "$_launcher_path" ]]; then
                    _launcher_hit=1
                    break
                fi
            done
            [[ $_launcher_hit -eq 1 ]] && rm -f -- "$link_path" 2>/dev/null || true
        done
    fi

    local applications_dir="$HOME/.local/share/applications"
    if [[ -d "$applications_dir" ]]; then
        local desktop_file exec_line icon_value icon_parent
        for desktop_file in "$applications_dir"/*.desktop; do
            [[ -f "$desktop_file" ]] || continue
            exec_line=$(sed -n 's/^Exec=//p' "$desktop_file" | head -n1) || true
            # Substring match covers quoted and unquoted Exec forms alike;
            # the absolute AppImage path is unique to this one target. The
            # exact-name suffix also covers Gear Lever's own integrations:
            # its AppImage folder is a user setting (e.g. ~/Appimages), so
            # the canonical ~/AppImages path does not always exist. Launchers
            # written by LinuxToys point at a stable path that is not named
            # after the AppImage, so match those explicitly too.
            local _desktop_hit=0 _launcher_path
            if [[ "$exec_line" == *"$target_path"* ||
                  "$exec_line" == *"/$appimage_file"* ]]; then
                _desktop_hit=1
            else
                for _launcher_path in "${_launchers[@]}"; do
                    if [[ "$exec_line" == *"$_launcher_path"* ]]; then
                        _desktop_hit=1
                        break
                    fi
                done
            fi
            [[ $_desktop_hit -eq 1 ]] || continue

            # Integrated icons live under a dedicated per-app directory (now
            # nested one level below ~/.local/share/linuxtoys/icons); dropping
            # the desktop file must not orphan them. Never touch icons itself.
            icon_value=$(sed -n 's/^Icon=//p' "$desktop_file" | head -n1) || true
            if [[ "$icon_value" == "$HOME/.local/share/linuxtoys/icons/"* ]]; then
                icon_parent="${icon_value%/*}"
                if [[ "$icon_parent" == "$HOME/.local/share/linuxtoys/icons" ]]; then
                    # Legacy flat icon file directly under icons/.
                    rm -f -- "$icon_value" 2>/dev/null || true
                elif [[ "$icon_parent" == "$HOME/.local/share/linuxtoys/icons/"* ]]; then
                    rm -rf -- "$icon_parent" 2>/dev/null || true
                fi
            fi
            rm -f -- "$desktop_file" 2>/dev/null || true

            if command -v update-desktop-database >/dev/null 2>&1; then
                update-desktop-database "$applications_dir" >/dev/null 2>&1 || true
            fi
        done
    fi

    local _launcher_path
    for _launcher_path in "${_launchers[@]}"; do
        rm -f -- "$_launcher_path" "${_launcher_path}.original" 2>/dev/null || true
    done
    return 0
}

# Resolve an installed AppImage from desktop entries written by either
# LinuxToys or Gear Lever. Prints the first absolute Exec/TryExec path that
# ends in the given bare AppImage filename.
_pkg_appimage_path_from_desktop () {
    local bare_name="${1:-}"
    [[ -n "$bare_name" && "$bare_name" != */* ]] || return 1
    local applications_dir="$HOME/.local/share/applications"
    [[ -d "$applications_dir" ]] || return 1
    python3 - "$applications_dir" "$bare_name" <<'PY'
import glob
import os
import shlex
import sys

applications_dir, bare_name = sys.argv[1], sys.argv[2]
for desktop_file in sorted(glob.glob(os.path.join(applications_dir, "*.desktop"))):
    try:
        with open(desktop_file, encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        continue
    for line in lines:
        if not (line.startswith("Exec=") or line.startswith("TryExec=")):
            continue
        value = line.split("=", 1)[1].strip()
        try:
            tokens = shlex.split(value, posix=True)
        except ValueError:
            tokens = value.split()
        candidates = []
        for token in tokens:
            candidates.append(token)
            if "=" in token and not token.startswith("/"):
                candidates.append(token.split("=", 1)[1])
        for candidate in candidates:
            if (
                candidate.startswith("/")
                and os.path.basename(candidate) == bare_name
                and os.path.exists(candidate)
            ):
                print(candidate)
                sys.exit(0)
sys.exit(1)
PY
}

pkg_appimage_rm () {
    local skip_appends=0 appimage_file
    if [[ "${1:-}" == --skip-appends ]]; then
        skip_appends=1
        shift
    fi
    [[ $# -gt 0 ]] || return 0

    # Normalize each operand to a bare name and resolve it to the absolute
    # path of the file that is actually installed. Accept a full path or
    # ./name on input but strip it down; reject only genuinely unsafe values
    # (option injection / traversal).
    # A recorded name with no matching file is NOT an error: the removal's
    # desired end state is already reached, so converge as a no-op. Failing
    # here would abort the generating uninstall script (set -eo pipefail)
    # before its registry cleanup step and leave the app permanently
    # "installed/removable", making the user retry a finished removal forever.
    local -a _targets=() _absent=() _names=()
    for appimage_file in "$@"; do
        [[ "$appimage_file" != -* ]] || return 1
        appimage_file="${appimage_file##*/}"
        [[ "$appimage_file" != "." && "$appimage_file" != ".." && -n "$appimage_file" ]] || return 1

        if [[ -e "$HOME/AppImages/$appimage_file" || -L "$HOME/AppImages/$appimage_file" ]]; then
            _targets+=("$HOME/AppImages/$appimage_file")
            _names+=("$appimage_file")
            continue
        fi
        # Self-heal: the recorded name may be stale (Gear Lever renames by
        # internal metadata). Match a single AppImage case-insensitively.
        # `|| true` inside both pipelines: when ~/AppImages does not exist
        # at all, find's nonzero status must not trip set -eo pipefail and
        # abort the uninstall script mid-removal.
        local _resolved
        # A self-update may have replaced the versioned filename with a newer
        # sibling; resolve it through the shared AppImage family matcher before
        # falling back to exact-name searches.
        if [[ -f "$SCRIPT_DIR/app/appimage_shortcut.py" && -d "$HOME/AppImages" ]]; then
            _resolved=$(python3 "$SCRIPT_DIR/app/appimage_shortcut.py" resolve "$HOME/AppImages/$appimage_file" 2>/dev/null || true)
            if [[ -n "$_resolved" && -f "$_resolved" ]]; then
                _targets+=("$_resolved")
                _names+=("$appimage_file")
                continue
            fi
        fi
        _resolved=$(
            find "$HOME/AppImages" -maxdepth 1 -type f \
                \( -iname '*.appimage' -o -iname '*.AppImage' \) \
                -iname "$appimage_file" -printf '%f\n' 2>/dev/null | head -n1
            true
        )
        if [[ -z "$_resolved" ]]; then
            _resolved=$(
                find "$HOME/AppImages" -maxdepth 1 -type f \
                    -iname '*.appimage' -printf '%f\n' 2>/dev/null |
                    awk -v target="${appimage_file%.*}" \
                        'BEGIN{IGNORECASE=1} { base=$0; sub(/\.[^.]*$/, "", base); if (base == target) { print $0; exit } }' 2>/dev/null
                true
            )
        fi
        if [[ -n "$_resolved" ]]; then
            _targets+=("$HOME/AppImages/$_resolved")
            _names+=("$appimage_file")
            continue
        fi
        # Desktop entries left by LinuxToys or Gear Lever carry the absolute
        # AppImage path in Exec/TryExec, even with a custom integration folder.
        _resolved=$(_pkg_appimage_path_from_desktop "$appimage_file" 2>/dev/null || true)
        # Older Gear Lever records may only be resolvable through its own
        # listing; querying its CLI is pointless when it is not installed.
        if [[ -z "$_resolved" ]] && _pkg_appimage_gearlever_installed; then
            _resolved=$(_pkg_appimage_gearlever_lookup "$appimage_file")
        fi
        if [[ -n "$_resolved" ]]; then
            _targets+=("$_resolved")
            _names+=("$appimage_file")
            continue
        fi
        # Gear Lever's CLI can only remove an existing file, so there
        # is nothing left to uninstall; keep the name recorded below.
        _absent+=("$appimage_file")
        _names+=("$appimage_file")
    done

    # Use Gear Lever for removal on systemd systems, BEFORE scrubbing launch
    # artifacts: Gear Lever's CLI identifies an integrated AppImage by scanning
    # ~/.local/share/applications (list_installed matches the file argument
    # against the desktop entry's TryExec path). _pkg_appimage_cleanup_artifacts
    # deletes that very entry, so running it first unregisters the app under
    # Gear Lever's feet and makes every --remove fail with
    # "Error: AppImage not integrated" — the direct-rm fallback then fired on
    # every single removal. Let Gear Lever trash the AppImage and its own
    # desktop file/icons first; the artifact scrub below only needs to catch
    # whatever is left.
    # CLI constraints (verified against upstream Cli.py and Flathub 4.6.2,
    # end-to-end on a live install): the invoked option must be the FIRST
    # argument (`-y --remove` launches the GUI instead of removing);
    # --remove accepts exactly ONE file per invocation, so loop over the
    # targets; and the file must be passed as an ABSOLUTE path — the CLI
    # matches it by exact string equality (a.file_path == g_file.get_path()),
    # and a relative name never matches even when the file is integrated.
    # --yes skips the interactive prompt; the piped "y" covers older CLI
    # builds without it. Never propagate a per-file failure: verify the actual
    # result and fall back to LinuxToys' own removal so the operation
    # converges instead of failing identically on every retry.
    local _gearlever_status=0 _remove_output
    if is_systemd && [[ ${#_targets[@]} -gt 0 ]] && _pkg_appimage_gearlever_installed; then
        (
            for appimage_file in "${_targets[@]}"; do
                # Capture and filter per file: Gear Lever's sandbox prints
                # benign GLib warnings on every start, and its raw prompt or
                # confirmation lines would otherwise leak unfiltered into the
                # terminal viewer.
                _remove_output=$(echo "y" | _lt_host_exec flatpak run it.mijorus.gearlever --remove --yes \
                    "$appimage_file" 2>&1) || true
                printf '%s\n' "$_remove_output" | _gearlever_filter_output
            done
        ) || _gearlever_status=$?

        local _still_present=0
        for appimage_file in "${_targets[@]}"; do
            if [[ -e "$appimage_file" || -L "$appimage_file" ]]; then
                _still_present=1
            fi
        done

        if [[ $_still_present -eq 1 ]]; then
            # Gear Lever only removes AppImages it integrated itself. A
            # LinuxToys-managed AppImage (the fallback path) is expected to
            # survive its --remove, so remove it directly without a warning:
            # this is the normal path, not a failure.
            for appimage_file in "${_targets[@]}"; do
                if [[ -e "$appimage_file" || -L "$appimage_file" ]]; then
                    rm -f -- "$appimage_file" || return $?
                fi
            done
        fi

        # Nothing may remain: any survivor means the removal failed.
        for appimage_file in "${_targets[@]}"; do
            if [[ -e "$appimage_file" || -L "$appimage_file" ]]; then
                return 1
            fi
        done
    elif [[ ${#_targets[@]} -gt 0 ]]; then
        # Manual removal for non-systemd systems
        for appimage_file in "${_targets[@]}"; do
            # Remove from AppImages directory
            if [[ -e "$appimage_file" || -L "$appimage_file" ]]; then
                rm -f -- "$appimage_file" || return $?
            fi
        done
    fi

    # Scrub launch artifacts for every target, present or already gone — AFTER
    # the removal paths above, so Gear Lever can still see its own desktop
    # entries while removing. The generated uninstall script runs under
    # `set -eo pipefail`, so every statement here must be failure-tolerant:
    # any unguarded probe or tool failure would abort the script before its
    # registry cleanup step and resurrect exactly the stale-"Remover" loop
    # this removal path exists to converge. Keep guards on *every* fallible
    # line below.
    for appimage_file in "${_names[@]}"; do
        _pkg_appimage_cleanup_artifacts "$appimage_file" || true
    done

    # Record the removal so the transaction stays descriptive, even when the
    # target had already disappeared upstream.
    [[ $skip_appends -eq 1 ]] || _append_transmap "appimage rm ${_names[*]}"
    return 0
}

# Repair a broken npm installation. A bare "command -v npm" is not enough to
# prove npm is usable: a dangling /usr/bin/npm symlink (e.g. left behind when
# a global npm self-install is later reverted by the package manager) or a
# Node.js removed from under an installed npm package both fail the PATH
# lookup, while the package manager still reports npm as installed — so a
# plain pkg_install prints "already installed, skipping" and every later npm
# call dies with the confusing "env: 'npm': No such file or directory" from
# the sudo_ env wrapper. This helper reinstalls the distro npm package
# outright (apt/dnf/zypper/pacman pull Node.js back in where npm depends on
# it), or performs the regular first-time install when the package is absent,
# mirroring the distro mapping in pkg_npm. When no supported distro matches,
# nothing is done and callers keep their original failure path.
_pkg_npm_repair () {
    local _npm_pkg="npm"
    if is_fedora || is_ostree || is_rhel; then
        _npm_pkg="nodejs-npm"
    fi
    pkg_exists "$_npm_pkg"
    if [[ ${#pkg_found[@]} -gt 0 ]]; then
        if is_ubuntu || is_debian; then
            interrupted_apt_guard
            apt_transaction sudo_ apt-get install -y --reinstall "$_npm_pkg" || fatal "Failed to reinstall npm"
        elif is_arch || is_cachy; then
            pacman_lock_guard
            pacman_transaction sudo_ pacman -S --noconfirm "$_npm_pkg" || fatal "Failed to reinstall npm"
        elif is_ostree; then
            rpm_ostree_transaction sudo_ rpm-ostree install --allow-inactive "$_npm_pkg" || fatal "Failed to reinstall npm"
        elif is_fedora || is_rhel; then
            dnf_transaction sudo_ dnf reinstall -y "$_npm_pkg" || fatal "Failed to reinstall npm"
        elif is_suse; then
            zypper_transaction sudo_ zypper in -y --force "$_npm_pkg" || fatal "Failed to reinstall npm"
        else
            return 0
        fi
        npm --version &>/dev/null || fatal "npm is still unusable after reinstalling it"
    else
        if is_rhel; then
            rpmfusion_chk "$_npm_pkg" && pkg_install "$_npm_pkg"
        else
            pkg_install "$_npm_pkg"
        fi
    fi
}

_pkg_npm_self_upgrade () {
    local -a _self_flags=("$@")
    local _self_log
    if _self_log=$(npm install -g "${_self_flags[@]}" npm 2>&1); then
        return 0
    fi
    if grep -qiE 'EBADENGINE|Unsupported engine|Not compatible with your version of node/npm' <<<"$_self_log"; then
        warn "The latest npm requires a newer Node.js than the one installed; keeping the current npm."
        return 1
    fi
    # Not an engine refusal: escalate as any other failing npm install would,
    # through the resolved npm binary so root's PATH cannot miss it.
    local _npm_bin
    _npm_bin="$(command -v npm 2>/dev/null)" || _npm_bin="npm"
    sudo_ "$_npm_bin" install -g "${_self_flags[@]}" npm || fatal "Failed to install npm package npm"
}

pkg_npm () {
    # Functional check rather than a bare "command -v npm": a dangling npm
    # symlink or a Node.js removed under an installed npm package fails this
    # while the package manager still lists npm as installed, which previously
    # made pkg_install skip with "already installed" and left every later npm
    # call dying with "env: 'npm': No such file or directory" under the sudo_
    # env wrapper (see _pkg_npm_repair).
    if ! npm --version &>/dev/null; then
        _pkg_npm_repair
    fi
    # Resolved once for the escalated calls below: sudo_ runs commands through
    # root's environment, whose PATH may not contain a user-local npm — the
    # other half of the "env: 'npm': No such file or directory" failures.
    local _npm_bin
    _npm_bin="$(command -v npm 2>/dev/null)" || _npm_bin="npm"
    # PATH config
    for rc in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
        if [ -f "$rc" ]; then
            # Check if PATH modification for .npm-global/bin already exists in the file
            if ! grep -E "PATH=.*/home/$USER/.npm-global/bin|/home/$USER/\.npm-global/bin" "$rc" > /dev/null 2>&1; then
                prep_edit "$rc"
                echo "export PATH=\"/home/$USER/.npm-global/bin:\$PATH\"" >> "$rc"
                export PATH="/home/$USER/.npm-global/bin:$PATH" # handle current term viewer only in case it's not already in PATH
            fi
        fi
    done
    # for fish shells
    fish_config="$HOME/.config/fish/config.fish"
    if [ -f "$fish_config" ]; then
        if ! grep -E "set.*PATH.*/home/$USER/.npm-global/bin|/home/$USER/\.npm-global/bin" "$fish_config" > /dev/null 2>&1; then
            prep_edit "$fish_config"
            echo "set -gx PATH /home/$USER/.npm-global/bin \$PATH" >> "$fish_config"
            export PATH="/home/$USER/.npm-global/bin:$PATH"
        fi
    fi

    local -a flags=()
    local -a packages=()
    # Separate flags from package names, filtering out -g flag
    for arg in "$@"; do
        if [[ "$arg" == -* ]]; then
            if [[ "$arg" != "-g" && "$arg" != "--global" ]]; then
                flags+=("$arg")
            fi
        else
            packages+=("$arg")
        fi
    done
    for pkg in "${packages[@]}"; do
        if ! npm list -g "$pkg" &>/dev/null; then
            if [[ "$pkg" == "npm" ]]; then
                # Installing npm through npm is a self-upgrade, not a regular
                # package: an engine-incompatible Node makes npm refuse it
                # outright. Skipped upgrades leave the existing npm in place,
                # so only real upgrades are recorded for reversal.
                if _pkg_npm_self_upgrade "${flags[@]}"; then
                    _append_transmap "npm $pkg"
                fi
            else
                { npm install -g "${flags[@]}" "$pkg" 2>/dev/null || sudo_ "$_npm_bin" install -g "${flags[@]}" "$pkg"; } || fatal "Failed to install npm package $pkg"
                _append_transmap "npm $pkg"
            fi
        fi
    done
}

# Bun installs global package binaries in $HOME/.bun/bin no matter where the
# bun executable itself came from. Keep that directory on PATH for this run and
# persist it once in the user's existing shell startup files.
_bun_ensure_path () {
    local bun_bin_dir="$HOME/.bun/bin" target
    local marker='# LinuxToys: expose Bun global binaries to PATH'
    local posix_line='case ":$PATH:" in *":$HOME/.bun/bin:"*) ;; *) export PATH="$HOME/.bun/bin:$PATH" ;; esac'
    local fish_line='contains -- "$HOME/.bun/bin" $PATH; or set -gx PATH "$HOME/.bun/bin" $PATH'
    case ":${PATH:-}:" in
        *":$bun_bin_dir:"*) ;;
        *) PATH="$bun_bin_dir${PATH:+:$PATH}" ;;
    esac
    export PATH
    for target in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
        if [[ -f "$target" ]] && ! grep -Fq '.bun/bin' "$target" 2>/dev/null; then
            prep_edit "$target"
            printf '%s\n%s\n' "$marker" "$posix_line" >> "$target" \
                || die "Failed to add Bun to PATH in $target"
        fi
    done
    target="$HOME/.config/fish/config.fish"
    if [[ -f "$target" ]] && ! grep -Fq '.bun/bin' "$target" 2>/dev/null; then
        prep_edit "$target"
        printf '%s\n%s\n' "$marker" "$fish_line" >> "$target" \
            || die "Failed to add Bun to PATH in $target"
    fi
    return 0
}

_bun_executable () {
    local candidate from_path
    from_path=$(type -P bun) || from_path=""
    for candidate in "$from_path" "${BUN_INSTALL:+$BUN_INSTALL/bin/bun}" \
        "$HOME/.bun/bin/bun" "${HOMEBREW_PREFIX:+$HOMEBREW_PREFIX/bin/bun}" \
        /home/linuxbrew/.linuxbrew/bin/bun "$HOME/.linuxbrew/bin/bun" \
        "$HOME/.brew/bin/bun" "$HOME/.hb/bin/bun"; do
        if [[ -n "$candidate" && -f "$candidate" && -x "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

_bun_package_name () {
    case "$1" in
        bun|bun-*|bun@*) return 0 ;;
    esac
    return 1
}

pkg_bun () {
    local bun_bin pkg
    if ! bun_bin=$(_bun_executable); then
        { curl -fsSL https://bun.sh/install | bash; } || fatal "Failed to install bun"
        bun_bin=$(_bun_executable) || fatal "Bun is unavailable after installation"
    else
        "$bun_bin" upgrade
    fi
    _bun_ensure_path
    for pkg in "$@"; do
        if ! "$bun_bin" list -g "$pkg" &>/dev/null; then
            "$bun_bin" install -g "$pkg" || fatal "Failed to install bun package $pkg"
            _append_transmap "bun $pkg"
        fi
    done
}

# Homebrew's installer rejects prefixes longer than its Linux default. A
# rootless install therefore uses the canonical ~/.linuxbrew only while that
# path fits, then shorter hidden prefixes for long home directories.
_brew_prefix_writable () {
    local prefix="${1:-}"
    [[ -n "$prefix" && "$prefix" = /* && "$prefix" != / ]] || return 1
    if [[ -e "$prefix" || -L "$prefix" ]]; then
        [[ -d "$prefix" && -w "$prefix" && -x "$prefix" ]]
    else
        [[ -w "$(dirname -- "$prefix")" ]]
    fi
}

_brew_user_prefix () {
    local default_prefix=/home/linuxbrew/.linuxbrew
    local max_len home candidate inherited
    max_len=${#default_prefix}
    [[ -n "${HOME:-}" ]] || return 1

    # Reuse an inherited writable prefix from an earlier shellenv, but never
    # one that Homebrew's installer would reject as too long.
    inherited="${HOMEBREW_PREFIX:-}"
    inherited="${inherited%/}"
    if [[ -n "$inherited" && "$inherited" = /* ]] \
        && (( ${#inherited} <= max_len )) \
        && _brew_prefix_writable "$inherited"; then
        printf '%s\n' "$inherited"
        return 0
    fi

    # Resolve the home path first: the installer canonicalizes the prefix and
    # then enforces the same length limit.
    home=$(readlink -f -- "$HOME" 2>/dev/null) || home="$HOME"
    for candidate in "$home/.linuxbrew" "$home/.brew" "$home/.hb"; do
        if (( ${#candidate} <= max_len )); then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

# Discover Homebrew in the standard prefix and the rootless fallbacks.
_brew_executable () {
    local candidate
    local from_path
    from_path=$(type -P brew) || from_path=""
    for candidate in "$from_path" "${HOMEBREW_PREFIX:+$HOMEBREW_PREFIX/bin/brew}" \
        /home/linuxbrew/.linuxbrew/bin/brew "$HOME/.linuxbrew/bin/brew" \
        "$HOME/.brew/bin/brew" "$HOME/.hb/bin/brew"; do
        if [[ -n "$candidate" && -f "$candidate" && -x "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

_brew_source_changed () {
    local cache_dir="$HOME/.cache/linuxtoys/homebrew-catalog"
    mkdir -p "$cache_dir" && touch "$cache_dir/source-changed"
}

# Homebrew formulae publish pkg-config metadata under <prefix>/lib/pkgconfig and
# <prefix>/share/pkgconfig. Resolve the prefix from the executable layout first;
# `brew --prefix` stays a last resort so the per-install check stays cheap.
_brew_prefix_from_executable () {
    local brew_bin="${1:-}" resolved candidate prefix
    [[ -n "$brew_bin" ]] || return 1
    resolved=$(readlink -f -- "$brew_bin" 2>/dev/null) || resolved=""
    # Standard layout: <prefix>/bin/brew, where brew is often a symlink into
    # <prefix>/Homebrew/bin/brew. Unwrap that repository level too.
    for candidate in "$brew_bin" "$resolved"; do
        [[ "$candidate" == */bin/brew ]] || continue
        prefix="${candidate%/bin/brew}"
        [[ "$prefix" = /* ]] || continue
        if [[ -d "$prefix/Cellar" ]]; then
            printf '%s\n' "$prefix"
            return 0
        fi
        if [[ "${prefix##*/}" = Homebrew && -d "${prefix%/Homebrew}/Cellar" ]]; then
            printf '%s\n' "${prefix%/Homebrew}"
            return 0
        fi
    done
    if [[ "${HOMEBREW_PREFIX:-}" = /* ]]; then
        printf '%s\n' "${HOMEBREW_PREFIX%/}"
        return 0
    fi
    if prefix=$(HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" --prefix 2>/dev/null) \
        && [[ "$prefix" = /* ]]; then
        printf '%s\n' "${prefix%/}"
        return 0
    fi
    return 1
}

_brew_pkgconfig_env () {
    local prefix="$1" pcdir
    for pcdir in "$prefix/share/pkgconfig" "$prefix/lib/pkgconfig"; do
        case ":${PKG_CONFIG_PATH:-}:" in
            *":$pcdir:"*) ;;
            *) PKG_CONFIG_PATH="$pcdir${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}" ;;
        esac
    done
    export PKG_CONFIG_PATH
}

_brew_pkgconfig_posix_block () {
    local prefix_q
    prefix_q=$(printf '%q' "$1") || return 1
    printf '%s\n' \
        '# LinuxToys: expose Homebrew libraries to pkg-config' \
        "_lt_brew_pc_prefix=$prefix_q" \
        'case ":${PKG_CONFIG_PATH:-}:" in *":$_lt_brew_pc_prefix/share/pkgconfig:"*) ;; *) PKG_CONFIG_PATH="$_lt_brew_pc_prefix/share/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}" ;; esac' \
        'case ":${PKG_CONFIG_PATH:-}:" in *":$_lt_brew_pc_prefix/lib/pkgconfig:"*) ;; *) PKG_CONFIG_PATH="$_lt_brew_pc_prefix/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}" ;; esac' \
        'unset _lt_brew_pc_prefix' \
        'export PKG_CONFIG_PATH'
}

_brew_pkgconfig_fish_block () {
    local prefix_q="$1"
    prefix_q=${prefix_q//\\/\\\\}
    prefix_q=${prefix_q//\'/\\\'}
    printf '%s\n' \
        '# LinuxToys: expose Homebrew libraries to pkg-config' \
        "contains -- '$prefix_q'/share/pkgconfig \$PKG_CONFIG_PATH; or set -gx PKG_CONFIG_PATH '$prefix_q'/share/pkgconfig \$PKG_CONFIG_PATH" \
        "contains -- '$prefix_q'/lib/pkgconfig \$PKG_CONFIG_PATH; or set -gx PKG_CONFIG_PATH '$prefix_q'/lib/pkgconfig \$PKG_CONFIG_PATH"
}

# Ensure both Homebrew pkg-config directories are visible in this run and in
# the user's shell startup files. Existing entries are left untouched.
_brew_ensure_pkgconfig () {
    local brew_bin="${1:-}" prefix="${2:-}" target
    local marker='# LinuxToys: expose Homebrew libraries to pkg-config'
    local -a posix_rcs=()
    if [[ -z "$prefix" ]]; then
        prefix=$(_brew_prefix_from_executable "$brew_bin") || return 1
    fi
    prefix="${prefix%/}"
    [[ "$prefix" = /* ]] || return 1
    _brew_pkgconfig_env "$prefix"
    if [[ -f "$HOME/.bashrc" ]]; then
        posix_rcs+=("$HOME/.bashrc")
    fi
    if [[ -f "$HOME/.zshrc" ]]; then
        posix_rcs+=("$HOME/.zshrc")
    fi
    for target in "${posix_rcs[@]}"; do
        if grep -Fq "$marker" "$target" 2>/dev/null; then
            continue
        fi
        prep_edit "$target"
        _brew_pkgconfig_posix_block "$prefix" >> "$target" \
            || die "Failed to update pkg-config paths in $target"
    done
    target="$HOME/.config/fish/config.fish"
    if [[ -f "$target" ]] && ! grep -Fq "$marker" "$target" 2>/dev/null; then
        prep_edit "$target"
        _brew_pkgconfig_fish_block "$prefix" >> "$target" \
            || die "Failed to update pkg-config paths in $target"
    fi
    return 0
}

_brew_formula_valid () {
    local formula="$1"
    # Simple formula: ^[[:alnum:]][[:alnum:]+_.@-]*$
    # Tap-qualified: <user>/<repo>/<formula> where user/repo match ^[[:alnum:]][[:alnum:]._-]*$ and formula matches simple regex
    if [[ "$formula" =~ ^[^/]+/[^/]+/[^/]+$ ]]; then
        local user="${formula%%/*}"
        local rest="${formula#*/}"
        local repo="${rest%%/*}"
        local frmla="${rest#*/}"
        # user segment
        [[ "$user" =~ ^[[:alnum:]][[:alnum:]._-]*$ ]] || return 1
        # repo segment
        [[ "$repo" =~ ^[[:alnum:]][[:alnum:]._-]*$ ]] || return 1
        # formula part
        [[ "$frmla" =~ ^[[:alnum:]][[:alnum:]+_.@-]*$ ]] || return 1
    else
        [[ "$formula" =~ ^[[:alnum:]][[:alnum:]+_.@-]*$ ]] || return 1
    fi
}

# Some Homebrew formulae are keg-only or publish executable proxies outside
# <prefix>/bin (rustup keeps cargo/rustc wrappers in its own prefix). Expose the
# formula's bin directory for this run and persist it once in existing shells.
_brew_ensure_formula_path () {
    local formula="${1:-}" brew_bin="${2:-}" prefix bin_dir target
    local marker bin_q fish_q
    _brew_formula_valid "$formula" || return 1
    if [[ -z "$brew_bin" ]]; then
        brew_bin=$(_brew_executable) || return 1
    fi
    prefix=$(HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" --prefix "$formula" 2>/dev/null) || return 1
    prefix="${prefix%/}"
    [[ "$prefix" = /* ]] || return 1
    bin_dir="$prefix/bin"
    case ":${PATH:-}:" in
        *":$bin_dir:"*) ;;
        *) PATH="$bin_dir${PATH:+:$PATH}" ;;
    esac
    export PATH
    marker="# LinuxToys: expose Homebrew $formula binaries to PATH"
    bin_q=$(printf '%q' "$bin_dir") || return 1
    for target in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
        if [[ -f "$target" ]] && ! grep -Fq "$marker" "$target" 2>/dev/null; then
            prep_edit "$target"
            {
                printf '%s\n' "$marker"
                printf '_lt_brew_formula_bin=%s\n' "$bin_q"
                printf '%s\n' 'case ":$PATH:" in *":$_lt_brew_formula_bin:"*) ;; *) PATH="$_lt_brew_formula_bin:$PATH" ;; esac'
                printf '%s\n' 'unset _lt_brew_formula_bin'
                printf '%s\n' 'export PATH'
            } >> "$target" || die "Failed to add Homebrew $formula to PATH in $target"
        fi
    done
    target="$HOME/.config/fish/config.fish"
    if [[ -f "$target" ]] && ! grep -Fq "$marker" "$target" 2>/dev/null; then
        fish_q="$bin_dir"
        fish_q=${fish_q//\\/\\\\}
        fish_q=${fish_q//\'/\\\'}
        prep_edit "$target"
        {
            printf '%s\n' "$marker"
            printf "contains -- '%s' \$PATH; or set -gx PATH '%s' \$PATH\n" "$fish_q" "$fish_q"
        } >> "$target" || die "Failed to add Homebrew $formula to PATH in $target"
    fi
    return 0
}

# Record only newly requested formulae; Brew owns their dependency resolution.
pkg_brew () {
    (( $# > 0 )) || return 0
    local brew_bin pak status
    if ! brew_bin=$(_brew_executable); then
        call_script brew || return "$?"
        brew_bin=$(_brew_executable) || die "Homebrew is not installed"
    fi
    _brew_ensure_pkgconfig "$brew_bin" \
        || die "Failed to configure pkg-config for Homebrew"
    for pak in "$@"; do
        _brew_formula_valid "$pak" || die "Invalid Homebrew formula name: $pak"
        if _bun_package_name "$pak"; then
            _bun_ensure_path
        fi
        if HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" list --formula --versions "$pak" 2>/dev/null | grep -q .; then
            echo "Homebrew formula $pak already installed, skipping."
            continue
        fi
        # Homebrew resolves and downloads formulae from its own taps, never
        # from the distro repositories: lock externally to the mirror
        # preflight (the brew bootstrap through call_script brew covers any
        # native packages it needs through pkg_install).
        runner_lock "package-transaction-external"
        status=0
        HOMEBREW_NO_ASK=1 "$brew_bin" install --formula "$pak" || status=$?
        runner_unlock
        # A failed command may nevertheless have installed the requested formula.
        # Record it before failing so the standard rollback can undo that change.
        if HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" list --formula --versions "$pak" 2>/dev/null | grep -q .; then
            _append_transmap "homebrew $pak"
        else
            (( status != 0 )) || status=1
        fi
        (( status == 0 )) || die "Failed to install Homebrew formula $pak"
    done
}

pkg_brew_remove () {
    (( $# > 0 )) || return 0
    local brew_bin pak status
    brew_bin=$(_brew_executable) || return 100
    for pak in "$@"; do
        _brew_formula_valid "$pak" || return 1
        if ! HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" list --formula --versions "$pak" 2>/dev/null | grep -q .; then
            continue
        fi
        runner_lock "package-removal"
        status=0
        HOMEBREW_NO_ASK=1 HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" uninstall --formula "$pak" || status=$?
        runner_unlock
        (( status == 0 )) || return "$status"
        if HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" list --formula --versions "$pak" 2>/dev/null | grep -q .; then
            return 1
        fi
    done
}

_brew_uninstall_manager () {
    local prefix="$1" brew_bin uninstall_file status=0
    # The prefix is recorded at installation, not inferred from arbitrary metadata.
    [[ "$prefix" = /* && "$prefix" != / && "$prefix" != /home && "$prefix" != "$HOME" ]] || return 1
    brew_bin="$prefix/bin/brew"
    [[ -x "$brew_bin" ]] || { _brew_source_changed; return 0; }
    uninstall_file=$(mktemp) || return 1
    if ! curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/uninstall.sh -o "$uninstall_file"; then
        rm -f "$uninstall_file"
        return 1
    fi
    # User-owned prefixes need no elevation. A legacy root-owned prefix goes
    # through sudo_, which prefers the polkit broker over a sudo password.
    if _brew_prefix_writable "$prefix"; then
        NONINTERACTIVE=1 /bin/bash "$uninstall_file" --path "$prefix" --force || status=$?
    else
        sudo_ env HOME="$HOME" NONINTERACTIVE=1 \
            /bin/bash "$uninstall_file" --path "$prefix" --force || status=$?
    fi
    rm -f "$uninstall_file"
    _brew_source_changed
    [[ ! -x "$brew_bin" ]] || return "$(( status != 0 ? status : 1 ))"
    return 0
}

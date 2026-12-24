#!/bin/bash
# name: sysup
# description: sysup_desc
# icon: topgrade.svg
# revert: no
# registry: no
# nixos: yes
# architectures: x86_64, aarch64
# requires-script-api: 1

# sysup is also launched directly by the headless updater service. The normal
# script preamble scans the file and exports these flags; set them here as a
# fallback so a direct launch still loads every helper library the update uses
# instead of failing with "command not found" partway through.
: "${FS_OPS:=1}"
: "${PACKAGE_OPS:=1}"
: "${MISC_OPS:=1}"
: "${HELPERS_OPS:=1}"
if [ -r "$SCRIPT_DIR/libs/nixsys.bash" ]; then
    : "${NIX_OPS:=1}"
fi
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_
[ ! -n "$UPD_SERVICE" ] && sudo_rq

# Dialog strings live in libs/lang/<code>.lib. The inline English floors keep
# the script legible when a synced language file predates these keys.
: "${sysup_relup_reboot:=A reboot is required before upgrading to the new release. Reboot, then run the system update again.}"

# Synced scripts can be newer than the installed app's shell libraries. Keep the
# NixOS probe available when sysinfo.bash predates is_nixos(), mirroring it.
if ! declare -F is_nixos >/dev/null 2>&1; then
    is_nixos() {
        [ -e /etc/NIXOS ] && [ -L /run/current-system ] && return 0
        local id="" id_like=""
        if [ -r /etc/os-release ]; then
            id=$(sed -n 's/^ID=//p' /etc/os-release | head -n1 | tr -d '"' | tr '[:upper:]' '[:lower:]')
            id_like=$(sed -n 's/^ID_LIKE=//p' /etc/os-release | head -n1 | tr -d '"' | tr '[:upper:]' '[:lower:]')
        fi
        case "$id" in
            nixos|nixos-*) return 0 ;;
        esac
        case " $id_like " in
            *" nixos "*) return 0 ;;
        esac
        return 1
    }
fi

# Synced scripts can be newer than the installed app's shell libraries. Keep the
# TUXEDO OS probe available when sysinfo.bash predates is_tuxedo(), mirroring it.
if ! declare -F is_tuxedo >/dev/null 2>&1; then
    is_tuxedo() {
        [ -r /etc/os-release ] || return 1
        local id=""
        id=$(sed -n 's/^ID=//p' /etc/os-release | head -n1 | tr -d '"' | tr '[:upper:]' '[:lower:]')
        [ "$id" = "tuxedo" ]
    }
fi

# Nix updates are optional: helper availability and an actual Nix installation
# are both checked by nix_update itself, so hosts without Nix (or with an older
# app whose synced sysup is newer than its libraries) skip this step instead of
# reporting a failed update.
sysup_nix_update() {
    declare -F nix_update >/dev/null 2>&1 || return 0
    nix_update
}

needs_reboot() {
    if is_ostree || is_ublue || is_gregos; then
        # rpm-ostree stages a new deployment that only takes effect on reboot.
        # The 'staged' flag marks the deployment queued to boot next.
        local status_json
        if [ "$UPD_SERVICE" = "1" ]; then
            status_json=$(rpm-ostree status --json 2>/dev/null)
        else
            status_json=$(sudo_ rpm-ostree status --json 2>/dev/null)
        fi
        printf '%s' "$status_json" | grep -q '"staged"[[:space:]]*:[[:space:]]*true'
        return $?
    elif is_nixos; then
        # A NixOS switch updates the running system immediately, but a changed
        # kernel only takes effect after reboot. Compare the current generation
        # with the one that booted.
        [ -e /run/current-system/kernel ] && [ -e /run/booted-system/kernel ] || return 1
        local current_kernel booted_kernel
        current_kernel=$(readlink -f /run/current-system/kernel 2>/dev/null) || current_kernel=""
        booted_kernel=$(readlink -f /run/booted-system/kernel 2>/dev/null) || booted_kernel=""
        [ -n "$current_kernel" ] && [ "$current_kernel" != "$booted_kernel" ]
    elif is_fedora || is_rhel; then
        # 'dnf needs-restarting -r' exits 0 when NO reboot is required and 1 when
        # a reboot IS required. Treat "reboot required" as a recommendation to
        # return 0 (reboot recommended), matching the other branches below.
        if [ "$UPD_SERVICE" = "1" ]; then
            dnf needs-restarting -r >/dev/null 2>&1
        else
            sudo_ dnf needs-restarting -r >/dev/null 2>&1
        fi
        # $? holds the dnf exit code: 0 = no reboot needed, 1 = reboot required.
        if [ $? -eq 1 ]; then
            return 0  # reboot required
        else
            return 1  # no reboot required
        fi
    elif is_debian || is_ubuntu; then
        [ -f /var/run/reboot-required ]
    elif is_arch || is_cachy || is_manjaro; then
        return 0 # no way of reliably checking for this on Arch-based distros, leave that to the user but always recommend it anyway
    elif is_suse; then
        sudo_ zypper needs-rebooting
    elif is_solus; then
        return 0 # no way of reliably checking for this on Solus, leave that to the user but always recommend it anyway
    fi
}
release_upgrade() {
    [ "$UPD_SERVICE" = "1" ] && return 1 # don't check for release upgrades if we're running as a background service
    if is_ubuntu; then
        { do-release-upgrade -c && return 0; } || return 1
    elif is_fedora; then
        # releases.json is a flat array of objects whose only field needed here
        # is "version". Extract it with grep/sed instead of jq: a system update
        # must never install a package just to check for the next release, and
        # jq is not part of the Fedora base install.
        fedora_version=$(curl -fsSL https://fedoraproject.org/releases.json 2>/dev/null |
            grep -o '"version"[[:space:]]*:[[:space:]]*"[^"]*"' |
            sed 's/.*"\([^"]*\)"$/\1/' |
            grep -v 'Beta' |
            sort -rn | head -1)
        if [[ -z "$fedora_version" ]]; then
            return 1  # Failed to fetch version info
        fi
        { [ "$VERSION_ID" != "$fedora_version" ] && return 0; } || return 1
    fi
}
offer_release_upgrade() {
    question "Release Upgrade" "$sysup_available" || return 1
}

# Upgrade with dnf, relaxing the transaction when repository sync lag breaks it.
# '--best' restricts every package to its newest build: when a repository has
# published a build whose dependency has not reached any enabled repository yet
# (RPM Fusion ffmpeg builds needing a just-bumped library are a recurring
# example), the strict transaction fails wholesale with "nothing provides ..."
# and nothing updates at all. dnf itself recommends --nobest for this case, and
# it works on both generations: dnf4 documents --nobest, dnf5 renamed the pair
# to --best/--no-best and kept --nobest as a compatibility alias (while
# --skip-broken was dropped for 'upgrade'). The affected packages stay at their
# current version and everything else still upgrades; a later run picks them up
# once the missing dependency reaches the repositories. Only a plain resolution
# failure relaxes the transaction: lock standbys (124) and signals (>=128) are
# returned untouched, like any bare transaction. The release-upgrade download
# below deliberately stays strict — a held-back package across a release
# boundary is a mixed-release system.
dnf_upgrade () {
    local status=0
    dnf_transaction "$@" || status=$?
    if (( status == 0 || status == 124 || status >= 128 )); then
        return "$status"
    fi
    local -a relaxed=()
    local arg best=0
    for arg in "$@"; do
        if [ "$arg" = "--best" ]; then
            relaxed+=(--nobest)
            best=1
        else
            relaxed+=("$arg")
        fi
    done
    if (( best == 0 )); then
        return "$status"
    fi
    warn "Best-candidate upgrade failed: a new package version needs dependencies that have not reached any enabled repository yet. Retrying with --nobest; the affected packages are held back and everything else still updates."
    dnf_transaction "${relaxed[@]}"
}

# Upgrade with apt, recovering the run when the repositories are out of sync
# with their own package pool. A mirror can move the package pool forward (or
# drop superseded builds) while its package indexes — or a cache in front of
# them — still advertise the old builds: the just-updated lists then point at
# archives that answer "404 Not Found" and the upgrade aborts wholesale with
# apt's own "Unable to fetch some archives, maybe run apt update or try with
# --fix-missing?" hint. A plain re-run never heals it, because 'apt-get
# update' answers "Hit" for every index the local cache already holds — which
# is exactly what repeated manual retries of such a report show. On that
# failure signature, drop the cached archives and package indexes (forcing
# the refresh to re-download both straight from the mirror), refresh with
# extra acquire retries and replay the upgrade. If the repositories still
# cannot provide every archive, one final pass with --fix-missing completes
# the upgrade without the unavailable packages; a later update picks them up
# once the repositories catch up. Every other failure (broken dependencies,
# failing postinsts, lock standbys, signals) returns the original status
# untouched — replaying those just repeats the same outcome. Transactions run
# under the runner's 'set -eo pipefail', so every attempt reads its real
# status from PIPESTATUS inside an if-condition, which neutralizes errexit
# without masking the code.
_apt_upgrade_attempt () {
    # Stream one attempt to the terminal and retain its transcript in $1 for
    # diagnosis; the transcript is the current attempt's, since tee truncates.
    local log="$1"
    shift
    if apt_transaction "$@" 2>&1 | tee "$log"; then
        _apt_upgrade_status=${PIPESTATUS[0]}
    else
        _apt_upgrade_status=${PIPESTATUS[0]}
    fi
}

_apt_upgrade_discard_log () {
    # The /dev/null fallback transcript (broken TMPDIR) must never be removed.
    [ "$1" = "/dev/null" ] || rm -f -- "$1"
}

apt_upgrade () {
    local log status fetch_errors='Unable to fetch some archives|Hash Sum mismatch|Failed to fetch'
    # Without a capture file (broken TMPDIR) the attempt still streams to the
    # terminal but cannot be classified: the recovery never triggers, like a
    # bare apt_transaction call.
    log=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-apt.XXXXXX") || log=/dev/null
    _apt_upgrade_attempt "$log" "$@"
    status=$_apt_upgrade_status
    if (( status == 0 )); then
        _apt_upgrade_discard_log "$log"
        return 0
    fi
    if ! grep -Eq "$fetch_errors" "$log"; then
        _apt_upgrade_discard_log "$log"
        return "$status"
    fi
    warn "The APT repositories are out of sync with their package pool: the cached package lists advertise archives that are no longer there. Clearing the cached indexes and archives, refreshing and retrying the upgrade..."
    if [ "$UPD_SERVICE" = "1" ]; then
        apt_transaction apt-get clean || true
        apt_busy_wait
        find "${LINUXTOYS_APT_LISTS_DIR:-/var/lib/apt/lists}" -mindepth 1 -type f -delete || true
        if ! apt_transaction apt-get update -o Acquire::Retries=5; then
            _apt_upgrade_discard_log "$log"
            return "$status"
        fi
    else
        apt_transaction sudo_ apt-get clean || true
        apt_busy_wait
        sudo_ find "${LINUXTOYS_APT_LISTS_DIR:-/var/lib/apt/lists}" -mindepth 1 -type f -delete || true
        if ! apt_transaction sudo_ apt-get update -o Acquire::Retries=5; then
            _apt_upgrade_discard_log "$log"
            return "$status"
        fi
    fi
    _apt_upgrade_attempt "$log" "$@"
    status=$_apt_upgrade_status
    if (( status == 0 )); then
        _apt_upgrade_discard_log "$log"
        return 0
    fi
    if ! grep -Eq "$fetch_errors" "$log"; then
        _apt_upgrade_discard_log "$log"
        return "$status"
    fi
    warn "The APT repositories still cannot provide every package archive. Completing the upgrade without the unavailable packages; a later update picks them up once the repositories catch up."
    local -a fix_missing=("$@")
    fix_missing+=(--fix-missing)
    _apt_upgrade_attempt "$log" "${fix_missing[@]}"
    status=$_apt_upgrade_status
    _apt_upgrade_discard_log "$log"
    return "$status"
}

# Update Flatpak packages for one installation ($1: --user or --system, $2: "sudo" to elevate).
# Package refs are updated explicitly instead of a bare 'flatpak update': without REFs,
# flatpak also refreshes appstream metadata for every configured remote in one pass and
# fails wholesale — reporting a misleading "No such ref 'appstream2/...'" — when a single
# stale or unreachable remote breaks, masking the package updates that did succeed.
# Metadata is instead refreshed per remote afterwards, best-effort.
flatpak_update_installation() {
    local scope="$1" elevated="$2"
    local update_cmd=(flatpak update "$scope")
    local appstream_cmd=(flatpak update "$scope" --appstream)
    if [ "$elevated" = "sudo" ]; then
        update_cmd=(sudo_ "${update_cmd[@]}")
        appstream_cmd=(sudo_ "${appstream_cmd[@]}")
    fi

    local refs=()
    mapfile -t refs < <(flatpak list "$scope" --app --runtime --columns=application 2>/dev/null)
    if ((${#refs[@]})); then
        "${update_cmd[@]}" -y "${refs[@]}" || warn "Failed to upgrade Flatpaks"
    fi

    local remote
    while IFS= read -r remote; do
        [ -n "$remote" ] || continue
        "${appstream_cmd[@]}" "$remote" 2>/dev/null ||
            warn "Failed to update appstream metadata for Flatpak remote $remote"
    done < <(flatpak remotes "$scope" --columns=name 2>/dev/null)
}

# Update Homebrew formulae when Homebrew is installed. 'brew update' refreshes
# the formula metadata, then 'brew upgrade' upgrades every installed formula.
# Homebrew lives in the user's prefix and needs no elevation. Best-effort: a
# failure here should not abort the rest of the system update.
brew_update() {
    local brew_bin
    brew_bin=$(_brew_executable) || return 0
    "$brew_bin" update || { warn "Failed to refresh Homebrew metadata"; return 0; }
    "$brew_bin" upgrade -y || warn "Failed to upgrade Homebrew formulae"
}

# Update global Bun packages (bun install -g) for the invoking user. They live in
# the user's own Bun prefix, so this never runs as root: a root service run would
# update /root instead. Services start with a minimal PATH, so bun is also looked
# up where pkg_bun and Homebrew install it. Best-effort, like brew_update.
bun_update() {
    [ "$(id -u)" -ne 0 ] || return 0
    local bun_bin="" candidate
    for candidate in "$(type -P bun)" "${BUN_INSTALL:+$BUN_INSTALL/bin/bun}" "$HOME/.bun/bin/bun" \
        /home/linuxbrew/.linuxbrew/bin/bun "$HOME/.linuxbrew/bin/bun" \
        "$HOME/.brew/bin/bun" "$HOME/.hb/bin/bun"; do
        if [[ -n "$candidate" && -x "$candidate" ]]; then
            bun_bin=$candidate
            break
        fi
    done
    [[ -n "$bun_bin" ]] || return 0
    # bun exits 1 when no global packages were ever installed; that is not a failure.
    [[ -f "${BUN_INSTALL:-$HOME/.bun}/install/global/package.json" ]] || return 0
    "$bun_bin" update -g || warn "Failed to upgrade global Bun packages"
}

if [ "$UPD_SERVICE" = "1" ] && [ "$(id -u)" -ne 0 ]; then
    flatpak uninstall --user --unused --delete-data -y || warn "Failed to remove orphaned user Flatpaks"
    flatpak_update_installation --user ""
    brew_update
    bun_update
    sysup_nix_update || warn "Failed to update Nix packages"
    cleanup_orphan_desktops
    echo "$sysup_completed"
    exit 0
fi

echo "$sysup_starting"

# The native package-manager transactions below (rpm-ostree, dnf, apt, pacman,
# pamac, zypper, eopkg) are the one part of a system update that must not be
# interrupted: a Ctrl+C or a navigation away mid-transaction can leave the
# manager's databases or the system itself in a broken state. Hold the runner
# navigation lock for the whole distro branch so the terminal runner disables
# input (including Ctrl+C) and the Back button until the transactions finish.
# A run that dies inside the section is covered by the runner's on_child_exit,
# which always clears the lock. Only user-driven runs may take it: background
# service runs (UPD_SERVICE=1) have no terminal runner to honor the lock, and
# runner_lock's lazy CachyOS mirror preflight can exit a run outright on a
# failed ranking — an unattended update must never die mid-script from that.
# Outside the runner (LINUXTOYS_RUNNER_STATE unset) the lock is a no-op, so
# plain CLI launches are unaffected.
[ "$UPD_SERVICE" != "1" ] && runner_lock "package-transaction" ""
nix_native_update_done=0
if is_nixos; then
    # NixOS has no imperative distro package transaction: the system profile
    # and Home Manager are updated and rebuilt by the Nix subsystem.
    sysup_nix_update || fatal "Failed to update the NixOS system"
    nix_native_update_done=1
elif is_steamos; then
    # SteamOS-style immutables manage their packages through the OS image, so
    # there is nothing to do here. Flatpaks, Homebrew and git apps still update.
    :
elif is_ostree || is_ublue || is_gregos; then
    # rpm-ostree based immutables: pull and stage a new deployment. The staged
    # deployment is applied on the next reboot (see needs_reboot below).
    if [ "$UPD_SERVICE" = "1" ]; then
        rpm_ostree_transaction rpm-ostree update || fatal "Failed to update system image"
    else
        rpm_ostree_transaction sudo_ rpm-ostree update || fatal "Failed to update system image"
    fi
elif is_fedora || is_rhel; then
    if [ "$UPD_SERVICE" = "1" ]; then
        dnf_transaction dnf autoremove -y || die "Failed to remove orphaned packages"
        dnf_transaction dnf clean all || die "Failed to remove orphaned packages"
        dnf_transaction dnf -y makecache --refresh || die "Failed to remove orphaned packages"
    else
        dnf_transaction sudo_ dnf autoremove -y || die "Failed to remove orphaned packages"
        dnf_transaction sudo_ dnf clean all || die "Failed to remove orphaned packages"
        dnf_transaction sudo_ dnf -y makecache --refresh || die "Failed to remove orphaned packages"
    fi
    if [ "$UPD_SERVICE" = "1" ]; then
        dnf_upgrade dnf --refresh upgrade --best --allowerasing -y --setopt=throttle=2M || fatal "Failed to upgrade packages"
    else
        dnf_upgrade sudo_ dnf --refresh upgrade --best --allowerasing -y || fatal "Failed to upgrade packages"
    fi
    is_fedora && { release_upgrade &&
            if offer_release_upgrade; then
                dnf_transaction sudo_ dnf system-upgrade download --releasever=$fedora_version --best --allowerasing -y || fatal "Failed to download Fedora $fedora_version upgrade"
                dnf_transaction sudo_ dnf system-upgrade reboot || fatal "Failed to reboot for Fedora $fedora_version upgrade"
            fi
    }
elif is_debian || is_ubuntu; then
    interrupted_apt_guard
    # Refresh the package lists before upgrading: a background service can run
    # for days on the lists fetched at boot, and a LinuxToys release published
    # from its repository would otherwise stay invisible to the apt upgrade.
    if [ "$UPD_SERVICE" = "1" ]; then
        apt_transaction apt-get update || warn "Failed to refresh APT package lists"
    else
        apt_transaction sudo_ apt-get update || warn "Failed to refresh APT package lists"
    fi
    if { [ "$UPD_SERVICE" = "1" ] && apt-get -s autoremove 2>/dev/null | grep -q '^Remv '; } || sudo_ apt-get -s autoremove 2>/dev/null | grep -q '^Remv '; then
        # Orphan cleanup is best-effort. It also configures packages left
        # pending by an earlier failure, so a postinst problem here must not
        # abort the upgrade that can still complete the update (or report the
        # real failure) instead of stopping at a misleading cleanup error.
        if [ "$UPD_SERVICE" = "1" ]; then
            apt_transaction apt-get autoremove -y || warn "Failed to remove orphaned packages; continuing with the system upgrade"
        else
            apt_transaction sudo_ apt-get autoremove -y || warn "Failed to remove orphaned packages; continuing with the system upgrade"
        fi
    fi
    # TUXEDO OS disables 'apt-get upgrade' and requires full-upgrade/dist-upgrade.
    # --with-new-pkgs lets an upgraded LinuxToys release pull a newly added
    # runtime dependency instead of being held back; plain upgrade still never
    # removes installed packages (full-upgrade on TUXEDO may).
    apt_upgrade_verb="upgrade"
    if is_tuxedo; then
        apt_upgrade_verb="full-upgrade"
    fi
    if [ "$UPD_SERVICE" = "1" ]; then
        apt_upgrade apt-get "$apt_upgrade_verb" -y --allow-downgrades --with-new-pkgs -o Acquire::http::Dl-Limit=2048 -o Acquire::https::Dl-Limit=2048 || fatal "Failed to upgrade packages"
    else
        apt_upgrade sudo_ apt-get "$apt_upgrade_verb" -y --allow-downgrades --with-new-pkgs || fatal "Failed to upgrade packages"
    fi
    unset apt_upgrade_verb
    if is_ubuntu && [[ "$ID" == "ubuntu" ]] && release_upgrade; then
        # The full do-release-upgrade run refuses to start while a reboot
        # is pending (/var/run/reboot-required, often just created by the
        # package upgrade above), so offering it would only end in a
        # fatal failure. Skip the offer with a notice instead; after the
        # reboot the next update run re-offers the upgrade.
        if needs_reboot; then
            warn "$sysup_relup_reboot"
        elif offer_release_upgrade; then
            # do-release-upgrade runs through sudo_, whose env_reset strips
            # DISPLAY, so it falls back to its interactive text frontend and
            # needs terminal input. Release the navigation lock for it: the
            # upgrade was explicitly chosen through the dialog above, and a
            # locked terminal could never answer its prompts. The unlock after
            # the distro branch tolerates the already-released depth.
            [ "$UPD_SERVICE" != "1" ] && runner_unlock
            sudo_ do-release-upgrade || fatal "Failed to start Ubuntu release upgrade"
        fi
    fi
elif { is_arch || is_cachy; } && ! is_manjaro; then
    pacman_lock_guard
    orphaned_packages=$(pacman -Qdtq 2>/dev/null || true)
    if [[ -n "$orphaned_packages" ]]; then
        # Orphan removal runs under the runner lock, where terminal input is
        # disabled: auto-confirm like every other branch's removal (dnf/apt
        # autoremove, zypper rm, pamac --no-confirm), otherwise the run sits
        # forever on pacman's ":: Do you want to remove these packages?".
        pacman_transaction sudo_ pacman -Rns --noconfirm $orphaned_packages || fatal "Failed to remove orphaned packages"
    fi
    if [ "$ID" = "omarchy" ]; then
        omarchy-update -y
    else
        pacman_transaction sudo_ pacman -Syu --noconfirm --overwrite '*' || fatal "Failed to upgrade packages"
    fi
elif is_manjaro; then
    pacman_lock_guard
    pacman_transaction pamac remove --orphans --no-confirm || fatal "Failed to remove orphaned packages"
    pacman_transaction pamac update --no-confirm || fatal "Failed to upgrade packages"
elif is_suse; then
    mapfile -t orphaned_packages < <(
        zypper --xmlout packages --unneeded 2>/dev/null |
        sed -n 's/.*<solvable[^>]*name="\([^"]*\)".*/\1/p'
    )
    if (( ${#orphaned_packages[@]} )); then
        zypper_transaction sudo_ zypper -n rm --clean-deps "${orphaned_packages[@]}" || die "Failed to remove orphaned packages"
    fi
    zypper_transaction sudo_ zypper dup --no-recommends --auto-agree-with-licenses -y || fatal "Failed to upgrade packages"
elif is_solus; then
    if [ "$UPD_SERVICE" = "1" ]; then
        eopkg_transaction eopkg rmo -y || fatal "Failed to remove orphaned packages"
        eopkg_transaction eopkg up -y || fatal "Failed to upgrade packages"
    else
        eopkg_transaction sudo_ eopkg rmo -y || fatal "Failed to remove orphaned packages"
        eopkg_transaction sudo_ eopkg up -y || fatal "Failed to upgrade packages"
    fi
fi
# Release the navigation lock before the interruptible remainder: Flatpak,
# Snap, Homebrew and app updates are atomic or re-runnable. runner_unlock at
# depth zero is a no-op, so this also covers the Ubuntu release-upgrade path
# that already released the lock inside the branch above.
[ "$UPD_SERVICE" != "1" ] && runner_unlock

# Update Nix-managed packages when Nix is present: the NixOS system profile
# and/or Home Manager on any distro that has it. Home Manager's GPU-driver
# warning is captured by the rebuild helper and re-runs non-NixOS GPU setup.
if [ "$nix_native_update_done" -eq 0 ]; then
    sysup_nix_update || warn "Failed to update Nix packages"
fi

if command -v flatpak >/dev/null 2>&1; then
    if [ "$UPD_SERVICE" = "1" ]; then
        # Root context (background service). No --delete-data here or in the
        # sudo_ call below: --unused only removes runtimes, which own no
        # ~/.var/app data and no permission-store entries, so there is nothing
        # for it to delete; worse, --delete-data makes flatpak connect to the
        # session bus to reset portal permissions (org.freedesktop.impl.portal
        # .PermissionStore) and no session bus exists in this branch — the
        # uninstall would exit 1 right after the transaction completed.
        flatpak uninstall --system --unused -y || warn "Failed to remove orphaned system Flatpaks"
        flatpak_update_installation --system ""
    else
        flatpak uninstall --user --unused --delete-data -y || warn "Failed to remove orphaned user Flatpaks"
        flatpak_update_installation --user ""

        # Elevated flatpak must not use --delete-data either: sudo_ forwards
        # the desktop session's DBUS_SESSION_BUS_ADDRESS, and --delete-data
        # makes flatpak connect to the user's portal permission store over
        # that bus as root. The user's message bus only accepts connections
        # from that user, so it resets the root client's connection and
        # flatpak exits 1 with "error: Error receiving data: Connection reset
        # by peer" AFTER the uninstall transaction already completed — a
        # successful cleanup misreported as a failure. --delete-data would
        # also target root's $HOME here, not the invoking user's. The --user
        # pass above keeps it: it runs inside the user's session, where both
        # the data and the permission store are reachable.
        sudo_ flatpak uninstall --system --unused -y || warn "Failed to remove orphaned system Flatpaks"
        flatpak_update_installation --system sudo
    fi
fi
if command -v snap >/dev/null 2>&1 && command -v snapd >/dev/null 2>&1; then
    { [ "$UPD_SERVICE" = "1" ] && snap refresh; } || sudo_ snap refresh || warn "Failed to upgrade snap packages"
fi

# Drop leftover user menu launchers whose Flatpak/Snap/native targets were
# removed earlier in this update (or by previous uninstalls). Best-effort.
cleanup_orphan_desktops

# Update Homebrew formulae on any system where Homebrew is installed.
brew_update

# Update global Bun packages on any system where Bun is installed.
bun_update

# Update applications installed directly from GitHub/Codeberg releases through
# repository-list pkg_fromrelease transactions. A changed stable tag is enough;
# release tags are not assumed to follow semantic-version ordering.
if [[ "$UPD_SERVICE" != "1" ]] && git_app_versions; then
    for app in "${GIT_APPS[@]}"; do
        version_var="GIT_${app}_VERSION"
        repo_var="GIT_${app}_REPO"
        installed_version="${!version_var}"
        release_repo="${!repo_var}"

        latest_version=$(latest_release_version "$release_repo") || {
            warn "Failed to check release updates for $app"
            continue
        }

        if [[ "$latest_version" != "$installed_version" ]]; then
            echo "Updating $app: $installed_version -> $latest_version"
            # call_script dies (exiting the whole run) when nothing offers the app
            # any more. The subshell confines that to this app's warning.
            ( call_script "$app" ) || warn "Failed to update $app"
        fi
    done
fi

# Update AppImages installed from the AppImage catalog. Tracked apps record the
# resolved release (id, tag, repository) at install time; a changed stable tag
# from the same repository is enough to trigger a refresh. Tags are compared
# literally and are not assumed to follow semantic-version ordering.
if [[ "$UPD_SERVICE" != "1" ]] && appimage_app_versions; then
    for app in "${APPIMAGE_APPS[@]}"; do
        safe_app=$(printf '%s' "$app" | tr -c 'A-Za-z0-9_' '_')
        version_var="APPIMAGE_${safe_app}_VERSION"
        repo_var="APPIMAGE_${safe_app}_REPO"
        installed_version="${!version_var}"
        release_repo="${!repo_var}"
        [[ -n "$release_repo" ]] || continue

        latest_version=$(latest_release_version "$release_repo") || {
            warn "Failed to check release updates for $app"
            continue
        }

        if [[ "$latest_version" != "$installed_version" ]]; then
            echo "Updating $app: $installed_version -> $latest_version"
            pkg_appimage_update "$app" "$release_repo" "$installed_version" || warn "Failed to update $app"
        fi
    done
fi

# Update the FUSE 2 runtime library LinuxToys installed as a package file from
# the latest Debian stable suite (candidate-less Debian-family hosts; see
# _pkg_debian_stable_fuse2). Mirrors the git-release and AppImage passes
# above: user-driven runs only, best-effort, tracked by a fuse2-deb registry
# record written at install time.
if [[ "$UPD_SERVICE" != "1" ]] && command -v dpkg >/dev/null 2>&1 && fuse2_deb_versions && fuse2_deb_update; then
    :
fi

if needs_reboot; then
    if [ "$UPD_SERVICE" = "1" ]; then
        echo "$sysup_rebootreq"
    else
        zeninf "$sysup_rebootreq"
    fi
else
    { [ "$UPD_SERVICE" = "1" ] && echo "$sysup_completed"; } || zeninf "$sysup_completed"
fi

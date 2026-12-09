#!/usr/bin/env bash
# name: Java OpenJDK
# version: 1.0
# description: java_desc
# icon: java.svg
# compat: !steamos
# The direct `dnf repoquery` below is a read-only listing, not a transaction;
# the CachyOS mirror preflight keeps its usual lazy position (runner_lock
# inside pkg_install) instead of being armed before the first dialog.
# cachyos-mirrors-required: 0

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_

# Selection data shared between the menu and the install step:
# _fedora_labels/_fedora_pkgs: the discovered menu captions and the
# space-separated package names each one installs; _jdk_fedora_pkgs: the
# concrete packages chosen by the user.
_fedora_labels=()
_fedora_pkgs=()
_jdk_fedora_pkgs=()

# functions

# --- Fedora/RHEL/ostree repository discovery --------------------------------
# The Fedora-family menu is built from what the configured dnf repositories
# actually offer, so a release that retires a Java version (Fedora 45 dropped
# java-21-openjdk) or publishes a new one updates the menu by itself instead
# of waiting for a script update. Discovery mirrors the package preflight's
# own dnf backend (architecture_cli.py): read-only repoquery without a
# transaction lock, cache-only listing first, one unprivileged
# metadata-fetching retry when that fails or comes back empty, the same
# --assumeyes key-trust policy as the install path's `dnf -y` and the same
# stage timeouts (architecture_cli.py: 30s cached, 120s fetching). The menu
# can therefore only offer packages the preflight accepts; a stale cache can
# make the menu outdated, never unavailable. The historical list in java_in
# stays as the failure floor: no query result (offline host, broken dnf) may
# leave the user without the versions the release is known to carry.

# One read-only dnf listing stage: echoes one package name per line and
# returns 1 when dnf cannot list. $1 carries the global dnf mode
# ("--cacheonly" for the cached listing, "--assumeyes" for the
# metadata-fetching retry) and $2 the timeout seconds applied when the
# timeout(1) utility is available.
_fedora_java_repoquery() {
    local _mode="$1" _seconds="$2" _names _status=0
    if command -v timeout >/dev/null 2>&1; then
        _names=$(timeout "$_seconds" dnf "$_mode" repoquery --available --qf '%{name}\n' 'java-*-openjdk*') || _status=$?
    else
        _names=$(dnf "$_mode" repoquery --available --qf '%{name}\n' 'java-*-openjdk*') || _status=$?
    fi
    if (( _status == 0 )); then
        printf '%s\n' "$_names"
        return 0
    fi
    return 1
}

# Echo every java-*-openjdk package name the enabled repositories offer, one
# per line; returns 1 when no usable listing could be produced.
_fedora_java_available() {
    local _names
    if _names=$(_fedora_java_repoquery --cacheonly 30) &&
        [[ -n "${_names//[[:space:]]/}" ]]; then
        printf '%s\n' "$_names"
        return 0
    fi
    # The cached listing failed or came back empty: one unprivileged
    # metadata-fetching retry, exactly like the preflight's dnf backend,
    # which also retries when the cache-only listing is empty.
    if _names=$(_fedora_java_repoquery --assumeyes 120) &&
        [[ -n "${_names//[[:space:]]/}" ]]; then
        printf '%s\n' "$_names"
        return 0
    fi
    # dnf parses every configured repository before resolving any name, so one
    # root-only repository file makes the unprivileged listing fail even
    # though the install transaction can read it. The same read-only stages
    # then run under the root identity the transaction itself uses — the
    # retry _dnf_architecture_check gives the preflight on such hosts.
    # Guarded: synced scripts may run against an installed tree without the
    # helper.
    if declare -F _dnf_repo_configs_unreadable >/dev/null 2>&1 &&
        _dnf_repo_configs_unreadable; then
        if _names=$(sudo_ timeout 30 dnf --cacheonly repoquery --available --qf '%{name}\n' 'java-*-openjdk*') &&
            [[ -n "${_names//[[:space:]]/}" ]]; then
            printf '%s\n' "$_names"
            return 0
        fi
        if _names=$(sudo_ timeout 120 dnf --assumeyes repoquery --available --qf '%{name}\n' 'java-*-openjdk*') &&
            [[ -n "${_names//[[:space:]]/}" ]]; then
            printf '%s\n' "$_names"
            return 0
        fi
    fi
    return 1
}

# Upstream LTS cadence for the menu caption only: 8 and 11 are the historical
# LTS releases and, from 17 on, every fourth release is one (17, 21, 25, 29).
# The install logic never depends on this.
_jdk_is_lts() {
    local _version="$1"
    case "$_version" in
        8|11) return 0 ;;
    esac
    (( 10#$_version >= 17 && (10#$_version - 17) % 4 == 0 ))
}

# Build the Fedora/RHEL/ostree java selection menu from repository discovery:
# fills _fedora_labels (menu captions) and _fedora_pkgs (the space-separated
# package names each caption installs, in the same order) and returns 1 when
# the repositories produced no usable java package.
_fedora_java_menu() {
    local -a _names=() _versions=()
    local -A _base_of=() _devel_of=()
    local _name _version _base _pkg _caption
    local _latest="" _latest_devel=""

    _fedora_labels=()
    _fedora_pkgs=()
    mapfile -t _names < <(_fedora_java_available | sort -u)

    for _name in "${_names[@]}"; do
        case "$_name" in
            java-latest-openjdk)
                _latest=1
                ;;
            java-latest-openjdk-devel)
                _latest_devel=1
                ;;
            java-*-openjdk-devel)
                _version="${_name#java-}"
                _version="${_version%-openjdk-devel}"
                # RHEL's historical Java 8 name is java-1.8.0-openjdk.
                case "$_version" in
                    1.*.0) _version="${_version#1.}"; _version="${_version%.0}" ;;
                esac
                if [[ "$_version" =~ ^[0-9]+$ ]]; then
                    _devel_of["$_version"]=1
                fi
                ;;
            java-*-openjdk)
                _version="${_name#java-}"
                _version="${_version%-openjdk}"
                case "$_version" in
                    1.*.0) _version="${_version#1.}"; _version="${_version%.0}" ;;
                esac
                # Only real version packages become menu entries. The base name
                # is kept so RHEL's java-1.8.0-openjdk installs under its own
                # name, and a version reachable through two names is recorded
                # once.
                if [[ "$_version" =~ ^[0-9]+$ && -z "${_base_of[$_version]:-}" ]]; then
                    _base_of["$_version"]="$_name"
                    _versions+=("$_version")
                fi
                ;;
        esac
    done

    if (( ${#_versions[@]} > 1 )); then
        mapfile -t _versions < <(printf '%s\n' "${_versions[@]}" | sort -n)
    fi

    for _version in "${_versions[@]}"; do
        _base="${_base_of[$_version]}"
        _pkg="$_base"
        if [[ -n "${_devel_of[$_version]:-}" ]]; then
            _pkg="$_pkg ${_base}-devel"
        fi
        _caption="Java ${_version}"
        if _jdk_is_lts "$_version"; then
            _caption="$_caption LTS"
        fi
        _fedora_labels+=("$_caption")
        _fedora_pkgs+=("$_pkg")
    done

    if [[ -n "$_latest" ]]; then
        _pkg="java-latest-openjdk"
        if [[ -n "$_latest_devel" ]]; then
            _pkg="$_pkg java-latest-openjdk-devel"
        fi
        _fedora_labels+=("Java Latest")
        _fedora_pkgs+=("$_pkg")
    fi

    (( ${#_fedora_labels[@]} > 0 ))
}

jdk_install() {
    local -a packages=()
    # Fedora/RHEL/ostree selections discovered at menu time already name the
    # exact repository packages. The per-version mapping below serves the
    # failure-floor menu and the other distributions.
    if (( ${#_jdk_fedora_pkgs[@]} > 0 )); then
        packages+=("${_jdk_fedora_pkgs[@]}")
    fi

    local -a javas=(
        "$_jdk8"
        "$_jdk11"
        "$_jdk17"
        "$_jdk21"
        "$_jdk25"
        "$_jdk_latest"
    )
    local jav
    for jav in "${javas[@]}"; do
        [[ -n "$jav" ]] || continue

        if is_debian || is_ubuntu; then
            packages+=(
                "openjdk-${jav}-jdk"
                "openjdk-${jav}-jre"
            )

        elif is_fedora || is_rhel || is_ostree; then
            case "$jav" in
                21|25)
                    packages+=(
                        "java-${jav}-openjdk"
                        "java-${jav}-openjdk-devel"
                    )
                    ;;
                latest)
                    packages+=(
                        java-latest-openjdk
                        java-latest-openjdk-devel
                    )
                    ;;
                *)
                    warn "Java version ${jav} is not available in Fedora/RHEL repositories. Skipping."
                    ;;
            esac

        elif is_suse; then
            packages+=(
                "java-${jav}-openjdk"
                "java-${jav}-openjdk-devel"
            )

        elif is_solus; then
            case "$jav" in
                21|25)
                    packages+=("openjdk-${jav}")
                    ;;
                *)
                    warn "Java version ${jav} is not available in Solus repositories. Skipping."
                    ;;
            esac

        elif is_arch || is_cachy; then
            case "$jav" in
                8)
                    packages+=(jdk8-openjdk jre8-openjdk)
                    ;;
                11)
                    packages+=(jdk11-openjdk jre11-openjdk)
                    ;;
                17)
                    packages+=(jdk17-openjdk jre17-openjdk)
                    ;;
                21)
                    packages+=(jdk21-openjdk jre21-openjdk)
                    ;;
                25)
                    # Arch's rolling JDK/JRE metapackage tracks the current
                    # stable release; the legacy menu's Java 25 LTS and Java
                    # Latest captions both land here.
                    packages+=(jdk-openjdk jre-openjdk)
                    ;;
            esac
        fi
    done

    if (( ${#packages[@]} == 0 )); then
        die "No valid Java packages were selected."
    fi

    askpass
    pkg_install "${packages[@]}"
    info "$finishmsg"
}

java_in() {
    local chosen_javas
    local chosen_jav
    local -a javas=()
    local -a _pkg_parts=()
    local distro_group="other"
    local _fedora_dynamic=0
    local _label_index

    if is_fedora || is_rhel || is_ostree; then
        distro_group="fedora_rhel"
    elif is_solus; then
        distro_group="solus"
    fi

    while true; do
        case "$distro_group" in
            fedora_rhel)
                # The menu follows the versions the configured repositories
                # actually offer; the historical list below is the failure
                # floor for hosts where discovery could not run.
                if _fedora_java_menu; then
                    # Cancel closes the dialog and aborts; the rc is captured
                    # here because _fedora_dynamic's assignment below would
                    # otherwise overwrite $? before the check.
                    chosen_javas=$(listselect --title "Java JDK" --text "$msg277" "${_fedora_labels[@]}") || exit 100
                    _fedora_dynamic=1
                else
                    warn "Could not list the Java versions available in the repositories. Showing the default list; a version your release no longer carries may be refused at install time."
                    chosen_javas=$(listselect --title "Java JDK" --text "$msg277" "Java 21 LTS" "Java 25 LTS" "Java Latest") || exit 100
                    _fedora_dynamic=0
                fi
                ;;

            solus)
                chosen_javas=$(listselect --title "Java JDK" --text "$msg277" "Java 21 LTS" "Java 25 LTS") || exit 100
                ;;

            *)
                chosen_javas=$(listselect --title "Java JDK" --text "$msg277" "Java 8 LTS" "Java 11 LTS" "Java 17 LTS" "Java 21 LTS" "Java Latest") || exit 100
                ;;
        esac

        if [[ -z "$chosen_javas" ]]; then
            warn "Please select at least one Java version."
            continue
        fi
        mapfile -t javas <<< "$chosen_javas"

        _jdk_fedora_pkgs=()
        for chosen_jav in "${javas[@]}"; do
            if (( _fedora_dynamic )); then
                # Discovered captions map to the exact repository packages
                # recorded next to them, including RHEL's historical
                # java-1.8.0-openjdk names.
                for _label_index in "${!_fedora_labels[@]}"; do
                    if [[ "${_fedora_labels[_label_index]}" == "$chosen_jav" ]]; then
                        read -r -a _pkg_parts <<< "${_fedora_pkgs[_label_index]}"
                        _jdk_fedora_pkgs+=("${_pkg_parts[@]}")
                        break
                    fi
                done
            else
                case "$chosen_jav" in
                    "Java 8 LTS")
                        _jdk8="8"
                        ;;
                    "Java 11 LTS")
                        _jdk11="11"
                        ;;
                    "Java 17 LTS")
                        _jdk17="17"
                        ;;
                    "Java 21 LTS")
                        _jdk21="21"
                        ;;
                    "Java 25 LTS")
                        _jdk25="25"
                        ;;
                    "Java Latest")
                        if [[ "$distro_group" == "fedora_rhel" ]]; then
                            _jdk_latest="latest"
                        else
                            _jdk25="25"
                        fi
                        ;;
                esac
            fi
        done
        jdk_install
        break
    done
}

java_in

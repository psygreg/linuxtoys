# library of helpers and repository checkers
#
# Download a file from a URL, trying wget first and curl as a fallback.
# Usage: download_file <url> [output]
# Defaults to the last component of the URL path when output is omitted.
# Removes any partial or previous output before each attempt so a crashed
# fetcher cannot leave a stale file that looks like success. Succeeds only
# when one of the fetchers leaves a non-empty file behind.
download_file () {
    local url="$1"
    local output="${2:-}"
    local _name

    [ -n "$url" ] || return 1
    if [ -z "$output" ]; then
        _name="${url%%[?#]*}"
        _name="${_name##*/}"
        output="${_name:-download}"
    fi

    rm -f -- "$output"
    if command -v wget >/dev/null 2>&1 &&
        wget --tries=3 --waitretry=2 --timeout=30 -O "$output" "$url" &&
        [ -s "$output" ]; then
        return 0
    fi

    rm -f -- "$output"
    if command -v curl >/dev/null 2>&1 &&
        curl -fL --retry 3 --connect-timeout 15 --output "$output" -- "$url" &&
        [ -s "$output" ]; then
        return 0
    fi

    rm -f -- "$output"
    return 1
}

# Helper function to fetch from multiple sources with fallback
fetch_from_mirror () {
    local filename="$1"
    local github_url="$2"
    local gitea_url="$3"

    if download_file "$github_url" "$filename"; then
        return 0
    fi
    if download_file "$gitea_url" "$filename"; then
        return 0
    fi
    return 1
}

# Parse the DaVinci Resolve release feed shared by the Free and Studio
# branches of getresolve: the feed has already been fetched into $_releaseinfo;
# sets _pkgver, _releaseNum and _filever.
_davinci_parse_release() {
    _pkgver=$(printf "%s" "$_releaseinfo" | awk -F'[,:]' '{for(i=1;i<=NF;i++){if($i~/"major"/){print $(i+1)} if($i~/"minor"/){print $(i+1)} if($i~/"releaseNum"/){print $(i+1)}}}' | sed 'N;s/\n/./;N;s/\n/./')
    _releaseNum=$(printf "%s" "$_releaseinfo" | awk -F'[,:]' '{for(i=1;i<=NF;i++){if($i~/"releaseNum"/){print $(i+1)}}}')
    if [ "$_releaseNum" == "0" ]; then
        _filever=$(printf "%s" "$_releaseinfo" | awk -F'[,:]' '{for(i=1;i<=NF;i++){if($i~/"major"/){print $(i+1)} if($i~/"minor"/){print $(i+1)}}}' | sed 'N;s/\n/./')
    else
        _filever="${_pkgver}"
    fi
}

# Download DaVinci Resolve (Free or Studio, per $_upkgname) from Blackmagic Design.
# Sets _archive_name and _archive_run_name; the archive is left as ${_archive_name}.zip.
getresolve () {
    local pkgname="$_upkgname"
    local _product=""
    local _referid=""
    local _siteurl=""
    local _useragent="User-Agent: Mozilla/5.0 (X11; Linux ${CARCH}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/77.0.3865.75 Safari/537.36"
    _archive_name=""
    _archive_run_name=""

    if [ "$pkgname" == "davinci-resolve" ]; then
        _product="DaVinci Resolve"
        _referid='dfd43085ef224766b06b579ce8a6d097'
        _siteurl="https://www.blackmagicdesign.com/api/support/latest-stable-version/davinci-resolve/linux"
        _releaseinfo=$(curl -Ls "$_siteurl")
        _davinci_parse_release
        _archive_name="DaVinci_Resolve_${_filever}_Linux"
        _archive_run_name="DaVinci_Resolve_${_filever}_Linux"
    elif [ "$pkgname" == "davinci-resolve-studio" ]; then
        _product="DaVinci Resolve Studio"
        _referid='0978e9d6e191491da9f4e6eeeb722351'
        _siteurl="https://www.blackmagicdesign.com/api/support/latest-stable-version/davinci-resolve-studio/linux"
        _releaseinfo=$(curl -Ls "$_siteurl")
        _davinci_parse_release
        _archive_name="DaVinci_Resolve_Studio_${_filever}_Linux"
        _archive_run_name="DaVinci_Resolve_Studio_${_filever}_Linux"
    fi

    local _downloadId
    _downloadId=$(printf "%s" "$_releaseinfo" | sed -n 's/.*"downloadId":"\([^"]*\).*/\1/p')

    # Optional version check - uncomment if needed
    # if [[ $_expected_pkgver != "$_pkgver" ]]; then
    #     echo "Version mismatch"
    #     return 1
    # fi

    local _reqjson
    _reqjson="{\"firstname\": \"Arch\", \"lastname\": \"Linux\", \"email\": \"someone@archlinux.org\", \"phone\": \"202-555-0194\", \"country\": \"us\", \"street\": \"Bowery 146\", \"state\": \"New York\", \"city\": \"AUR\", \"product\": \"$_product\"}"
    _reqjson=$(printf '%s' "$_reqjson" | sed 's/[[:space:]]\+/ /g')
    _useragent=$(printf '%s' "$_useragent" | sed 's/[[:space:]]\+/ /g')
    local _useragent_escaped="${_useragent// /\\ }"

    _siteurl="https://www.blackmagicdesign.com/api/register/us/download/${_downloadId}"
    local _srcurl
    _srcurl=$(curl -s \
        -H 'Host: www.blackmagicdesign.com' \
        -H 'Accept: application/json, text/plain, */*' \
        -H 'Origin: https://www.blackmagicdesign.com' \
        -H "$_useragent" \
        -H 'Content-Type: application/json;charset=UTF-8' \
        -H "Referer: https://www.blackmagicdesign.com/support/download/${_referid}/Linux" \
        -H 'Accept-Encoding: gzip, deflate, br' \
        -H 'Accept-Language: en-US,en;q=0.9' \
        -H 'Authority: www.blackmagicdesign.com' \
        -H 'Cookie: _ga=GA1.2.1849503966.1518103294; _gid=GA1.2.953840595.1518103294' \
        --data-ascii "$_reqjson" \
        --compressed \
        "$_siteurl")

    download_file "$_srcurl" "${_archive_name}.zip" || die "Failed to download DaVinci Resolve"
}

# --- DaVinci Resolve installation probes ---
# Native installs (official installer, MakeResolveDeb, AUR packages) all land
# in /opt/resolve. DaVinciBox uses a fixed distrobox container name.

resolve_local_installed() {
    local root="${1:-/opt/resolve}"
    [ -f "$root/bin/resolve" ]
}

# `distrobox enter` creates a missing container when it runs interactively, so
# probes must list containers instead of entering an unknown name first.
resolve_dvbox_exists() {
    local container="${1:-davincibox}" listing names _id name _rest
    command -v distrobox >/dev/null 2>&1 || return 1

    # Prefer the container manager's label filter: `distrobox list` parses
    # `podman ps` line by line and can print broken rows when an image label
    # spans multiple lines.
    if command -v podman >/dev/null 2>&1; then
        names=$(podman ps -a --filter label=manager=distrobox --format '{{.Names}}' 2>/dev/null) \
            || names=""
        grep -Fxq -- "$container" <<< "$names" && return 0
    fi
    if command -v docker >/dev/null 2>&1; then
        names=$(docker ps -a --filter label=manager=distrobox --format '{{.Names}}' 2>/dev/null) \
            || names=""
        grep -Fxq -- "$container" <<< "$names" && return 0
    fi

    listing=$(distrobox list --no-color 2>/dev/null) \
        || listing=$(distrobox list 2>/dev/null) \
        || return 1
    while IFS='|' read -r _id name _rest; do
        name="${name#"${name%%[![:space:]]*}"}"
        name="${name%"${name##*[![:space:]]}"}"
        [ "$name" = "$container" ] && return 0
    done <<< "$listing"
    return 1
}

resolve_dvbox_installed() {
    local container="${1:-davincibox}" root="${2:-/opt/resolve}"
    resolve_dvbox_exists "$container" || return 1
    distrobox enter --no-tty "$container" -- test -f "$root/bin/resolve" >/dev/null 2>&1
}

# Deploy the crun wrapper needed for NVIDIA CDI containers on podman 6.2.0
# (podman issue #30233). Sets _dvbox_wrapper for the caller to pass through
# `--additional-flags "--runtime ..."`.
dvbox_prepare_crun_wrapper() {
    local _wrapper="$HOME/.local/linuxtoys/bin/crun-noidmap"
    local _crun_path _body
    _crun_path=$(command -v crun 2>/dev/null) || fatal "crun is not available for the container runtime wrapper."
    _body=$(cat <<'EOF'
#!/usr/bin/env bash
# LinuxToys crun wrapper: podman 6.2.0's CDI library wrongly injects
# "ridmap" mount options into CDI bind mounts whenever the container spec
# carries a user namespace (podman issue #30233). Rootless containers cannot
# create idmapped mounts of files owned by the initial user namespace, so crun
# aborts at start with "mount_setattr ...: Operation not permitted".
# Stripping the options restores plain bind mounts. The wrapper is a no-op
# when the options are absent, and only affects the container that was
# created with it.
_crun_real="__CRUN_PATH__"
_bundle=""
_next=""
for _arg in "$@"; do
    if [[ -n "$_next" ]]; then
        _bundle="$_arg"
        _next=""
    fi
    case "$_arg" in
        --bundle) _next=1 ;;
        -b) _next=1 ;;
        --bundle=*) _bundle="${_arg#--bundle=}" ;;
    esac
done
if [[ -n "$_bundle" && -f "$_bundle/config.json" ]] &&
    grep -q -e '"idmap"' -e '"ridmap"' "$_bundle/config.json"; then
    sed -z -E \
        -e 's/"idmap"[[:space:]]*,[[:space:]]*//g' \
        -e 's/[[:space:]]*,[[:space:]]*"idmap"//g' \
        -e 's/"ridmap"[[:space:]]*,[[:space:]]*//g' \
        -e 's/[[:space:]]*,[[:space:]]*"ridmap"//g' \
        -e 's/"ridmap"//g' \
        -e 's/"idmap"//g' \
        -i "$_bundle/config.json"
fi
exec "$_crun_real" "$@"
EOF
) || fatal "Failed to build the crun wrapper."
    _body="${_body//__CRUN_PATH__/${_crun_path}}"
    prep_dir "$(dirname "$_wrapper")"
    prep_create "$_wrapper"
    printf '%s\n' "$_body" > "$_wrapper" || fatal "Failed to write the crun wrapper."
    chmod 755 "$_wrapper" || fatal "Failed to set permissions on the crun wrapper."
    _dvbox_wrapper="$_wrapper"
}

clinfo_chk () {
    if ! command -v clinfo &>/dev/null; then
        _msg info "clinfo not found, installing..."
        pkg_install clinfo
    fi
    # Check if OpenCL acceleration is available
    local platform_count
    platform_count=$(clinfo 2>&1 | grep -m1 "Number of platforms" | grep -oE "[0-9]+$")

    if [ -n "$platform_count" ] && [ "$platform_count" -ge 1 ]; then
        _msg info "OpenCL acceleration is available ($platform_count platform(s) found)"
        return 0
    else
        _msg error "OpenCL acceleration is not available"
        return 1
    fi
}

enable_debian_nonfree () {
    if is_debian; then
        local updated=0
        if ! grep -qE "contrib" /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources 2>/dev/null; then
            if [ -f /etc/apt/sources.list ]; then
                prep_edit /etc/apt/sources.list
                sudo_ sed -i 's/main$/main contrib/' /etc/apt/sources.list
                updated=1
            fi
            if [ -f /etc/apt/sources.list.d/debian.sources ]; then
                prep_edit /etc/apt/sources.list.d/debian.sources
                sudo_ sed -i 's/^Components: \(.*\)$/Components: \1 contrib/' /etc/apt/sources.list.d/debian.sources
                updated=1
            fi
        fi
        if ! grep -qE "non-free" /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources 2>/dev/null; then
            if [ -f /etc/apt/sources.list ]; then
                prep_edit /etc/apt/sources.list
                sudo_ sed -i 's/main$/main non-free/' /etc/apt/sources.list
                updated=1
            fi
            if [ -f /etc/apt/sources.list.d/debian.sources ]; then
                prep_edit /etc/apt/sources.list.d/debian.sources
                sudo_ sed -i 's/^Components: \(.*\)$/Components: \1 non-free/' /etc/apt/sources.list.d/debian.sources
                updated=1
            fi
        fi
        if [ $updated -eq 1 ]; then
            sudo_ apt update
        fi
    fi
}

enable_debian_backports() {
    is_debian || return 1

    local codename="${VERSION_CODENAME:-}"
    case "$codename" in
    trixie|forky|bookworm|bullseye)
        ;;
    sid|unstable|testing)
        echo "Debian Backports is not applicable to the '$codename' suite." >&2
        return 1
        ;;
    *)
        codename="trixie"
        ;;
    esac

    # Do nothing when the correct Backports repository is already configured.
    if grep -RqsE \
        "^(Suites:[[:space:]]*|deb[[:space:]]+.*[[:space:]])${codename}-backports([[:space:]]|$)" \
        /etc/apt/sources.list \
        /etc/apt/sources.list.d/*.list \
        /etc/apt/sources.list.d/*.sources 2>/dev/null
    then
        return 0
    fi

    local source_file="/etc/apt/sources.list.d/debian-backports.sources"
    if [[ -e "$source_file" ]]; then
        prep_edit "$source_file"
    else
        prep_create "$source_file"
    fi
    sudo_ tee "$source_file" >/dev/null <<EOF
Types: deb
URIs: https://deb.debian.org/debian
Suites: ${codename}-backports
Components: main contrib non-free non-free-firmware
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF

    sudo_ apt update
}

# legacy function call support - kept here so older code and local user scripts won't break

multilib_chk() {
    call_script multilib
}

chaotic_aur_lib() {
    call_script chaotic
}

# Ensure RPM Fusion is configured. Terra's package set can conflict with RPM
# Fusion on Fedora atomic/ublue systems, so when Terra is configured and every
# named target package is already installed or available from the enabled
# repositories, the RPM Fusion setup is skipped. Callers that only need RPM
# Fusion as a prerequisite for specific packages should pass those package
# names; callers that need its repositories themselves (e.g. for EPEL) keep
# calling it without arguments.
rpmfusion_chk() {
    if [[ $# -gt 0 ]]; then
        local _terra=0 _repo_file _pkg _available _all_available=1
        if rpm -q terra-release &>/dev/null; then
            _terra=1
        else
            for _repo_file in /etc/yum.repos.d/terra.repo /usr/share/dnf5/repos.d/terra.repo; do
                if [[ -f $_repo_file ]]; then
                    _terra=1
                    break
                fi
            done
        fi
        if (( _terra )); then
            for _pkg in "$@"; do
                # Match virtual provides too: Terra ships distro-prefixed
                # packages (terra-xorg-x11-server-Xwayland, terra-gamescope)
                # that provide the generic name the callers install.
                rpm -q --whatprovides "$_pkg" &>/dev/null && continue
                _available=$(dnf -q repoquery --available --qf '%{name}' --whatprovides "$_pkg" 2>/dev/null) || _available=""
                if [[ -z $_available ]]; then
                    _all_available=0
                    break
                fi
            done
            if (( _all_available )); then
                return 0
            fi
        fi
    fi
    call_script rpmfusion
}

pip_lib() {
    call_script pip
}

flatpak_in_lib() {
    call_script flathub
}

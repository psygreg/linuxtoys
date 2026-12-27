# --- System Information Fetching ---

sysdetect() {
    source /etc/os-release || die "Failed to fetch OS information"
}
sysdetect_once() { [[ -n ${ID:-} ]] || sysdetect; }

# True-immutables (restricted bootc hosts) share SteamOS's installation policy,
# so compat.py folds them under the 'steamos' tag. Mirrors the app's
# compat.get_system_compat_keys() 'restricted_host' block (dakota, gnomeos,
# kde-linux). Keep this in sync with that logic.
is_restricted_host() {
    sysdetect_once
    local variant="${VARIANT_ID:-} ${VARIANT:-} ${NAME:-} ${PRETTY_NAME:-}"
    variant="${variant,,}"
    # bluefin-dakota and friends: bootc variants that report dakota identity,
    # matched via ID or the dakota/gnomeos markers in their variant fields.
    if [[ "$ID" =~ ^(dakota|bluefin-dakota)$ ]] ||
        [[ "$ID" == "bluefin" && ( "$variant" == *dakota* || " $ID_LIKE " == *" gnomeos "* ) ]]; then
        return 0
    fi
    # GNOME OS: ID or an explicit gnomeos marker in ID_LIKE.
    if [[ "$ID" == "gnomeos" || " $ID_LIKE " == *" gnomeos "* ]]; then
        return 0
    fi
    # KDE Linux.
    [[ "$ID" == "kde-linux" ]]
}
# Matches the compat.py 'steamos' tag: SteamOS proper plus the true-immutables
# (dakota, gnomeos, kde-linux) that share its install policy.
is_steamos() {
    sysdetect_once
    [[ "$ID" == "steamos" ]] || is_restricted_host
}
is_arch() { sysdetect_once && [[ ("$ID" =~ arch || "$ID" == "artix" || "$ID_LIKE" =~ arch) && "$ID" != "cachyos" && "$ID" != "steamos" ]]; }
is_cachy() { sysdetect_once && [[ "$ID" == "cachyos" ]]; }
is_fedora() { sysdetect_once && [[ "$ID" == "fedora" || ("$ID_LIKE" =~ "fedora" && "$ID" != "almalinux") ]] && [ ! -f /run/ostree-booted ]; }
is_ostree() { sysdetect_once && [[ ("$ID" == "fedora" || "$ID" == "rhel" || "$ID_LIKE" =~ "fedora" || "$ID_LIKE" =~ "rhel" || "$ID_LIKE" =~ "centos") ]] && command -v rpm-ostree &>/dev/null && [ -f /run/ostree-booted ]; }
# Universal Blue images (Bazzite, Bluefin, Aurora): rpm-ostree immutable systems
# with their own layering/update procedures. Mirrors the app's compat keys, so
# restricted bootc variants (bluefin-dakota and friends) are not reported as
# ublue — they follow the SteamOS policy instead.
is_ublue() {
    sysdetect_once
    [[ "$ID" =~ ^(bazzite|bluefin|aurora)$ ]] || return 1
    local variant="${VARIANT_ID:-} ${VARIANT:-} ${NAME:-} ${PRETTY_NAME:-}"
    [[ "${variant,,}" != *dakota* && ! "$ID_LIKE" =~ (^|[[:space:]])gnomeos([[:space:]]|$) ]] || return 1
    [ -f /run/ostree-booted ] && command -v rpm-ostree &>/dev/null
}
# GregOS: a custom Bazzite-based image. The booted container image reference is
# the source of truth (not /etc/os-release). Strips ostree transport prefixes
# and any ':tag' / '@sha256:' suffix, then matches the bare image name exactly.
# Mirrors compat.is_gregos(). Recognized variants: gregos, gregos-nvidia,
# gregos-nvidia-open, gregos-nova. Lookalikes such as gregos-tweaks or
# other/gregos must NOT match.
GREGOS_IMAGE_REF="ghcr.io/psygreg/gregos"
GREGOS_IMAGE_REFS=("$GREGOS_IMAGE_REF" "$GREGOS_IMAGE_REF-nvidia" "$GREGOS_IMAGE_REF-nvidia-open" "$GREGOS_IMAGE_REF-nova")
is_gregos() {
    [ -f /run/ostree-booted ] && command -v rpm-ostree &>/dev/null || return 1
    local ref core head name candidate
    ref=$(rpm-ostree status --json 2>/dev/null |
        python3 -c 'import json,sys
try:
    d=json.load(sys.stdin)
    for x in d.get("deployments",[]) or []:
        if x.get("booted"):
            print(x.get("container-image-reference") or "")
            break
except Exception:
    pass' 2>/dev/null) || return 1
    [ -n "$ref" ] || return 1

    core="${ref##*://}"
    head="${core%%/*}"
    [[ "$core" == */* && "$head" == *:* ]] && core="${core#*:}"
    name="${core%%@*}"
    [[ "${name##*/}" == *:* ]] && name="${name%:*}"
    for candidate in "${GREGOS_IMAGE_REFS[@]}"; do
        if [[ "$name" == "$candidate" ]]; then
            return 0
        fi
    done
    return 1
}
is_debian() { sysdetect_once && [[ ("$ID" == "debian" || "$ID" == "deepin" || "$ID_LIKE" =~ "debian") && ! ("$ID" == "ubuntu" || "$ID_LIKE" =~ "ubuntu") ]]; }
is_ubuntu() { sysdetect_once && [[ "$ID" == "ubuntu" || "$ID_LIKE" =~ "ubuntu" ]]; }
is_suse() {
    suse_leap=""
    sysdetect_once
    if [[ "$ID" == "suse" || "$ID" == "opensuse" || "$ID_LIKE" =~ "suse" ]]; then
        { [ "$ID" = "opensuse-leap" ] || [[ "$VERSION_ID" =~ ^[0-9]+\.[0-9]+$ ]]; } && suse_leap="1"
        return 0
    else
        return 1
    fi
}
is_solus() { sysdetect_once && [[ "$ID" == "solus" ]]; }
is_zorin() { sysdetect_once && [[ "$ID" == "zorin" ]]; }
is_rhel() { sysdetect_once && [[ ("$ID" == "rhel" || "$ID" == "centos" || "$ID" == "almalinux" || "$ID_LIKE" =~ "rhel") ]] && [ ! -f /run/ostree-booted ] && [[ "$ID" != "nobara" ]]; }
is_deepin() { sysdetect_once && [[ "$ID" == "deepin" ]]; }
# TUXEDO OS keeps ID=tuxedo across both its Ubuntu-based and Debian-based
# releases; ID_LIKE covers the base family (ubuntu/debian) separately.
is_tuxedo() { sysdetect_once && [[ "$ID" == "tuxedo" ]]; }
is_manjaro() { sysdetect_once && [[ "$ID" == "manjaro" || "$ID_LIKE" =~ "manjaro" ]]; }
# NixOS and derivatives. Mirrors compat.detect_nixos(): the activation marker
# /etc/NIXOS together with the booted /run/current-system link identifies a
# NixOS host (including derivatives with a custom os-release identity), while
# os-release covers environments without a mounted /run. A plain Nix install on
# another distribution can carry /etc/nixos/configuration.nix for a
# cross-install; that file alone must not mark the host as NixOS.
is_nixos() {
    [ -e /etc/NIXOS ] && [ -L /run/current-system ] && return 0
    if [ -r /etc/os-release ]; then
        local nixos_id nixos_like
        nixos_id=$(sed -n 's/^ID=//p' /etc/os-release | head -n1 | tr -d '"' | tr '[:upper:]' '[:lower:]')
        nixos_like=$(sed -n 's/^ID_LIKE=//p' /etc/os-release | head -n1 | tr -d '"' | tr '[:upper:]' '[:lower:]')
        [[ "$nixos_id" == "nixos" || "$nixos_id" == nixos-* ]] && return 0
        [[ " $nixos_like " == *" nixos "* ]] && return 0
    fi
    return 1
}

is_systemd() { [[ $(ps -p 1 -o comm= || readlink /sbin/init) =~ "systemd" ]]; }

# x86-64-v3 baseline (Haswell and newer): AVX2, BMI1/2, F16C, FMA, LZCNT,
# MOVBE, XSAVE plus the x86-64-v2 features. The kernel only exposes AVX/AVX2
# after enabling the required XSAVE state, so /proc/cpuinfo is authoritative
# for software built with -march=x86-64-v3. $1 optionally names another
# cpuinfo file so the probe can be tested without a matching CPU.
is_x86_64_v3() {
    [[ "$(uname -m)" == "x86_64" ]] || return 1
    local cpuinfo="${1:-/proc/cpuinfo}" flags feature
    flags=$(awk -F ':' '/^[[:space:]]*flags[[:space:]]*:/ { print $2; exit }' "$cpuinfo" 2>/dev/null)
    [[ -n "$flags" ]] || return 1
    for feature in cx16 lahf_lm popcnt pni sse4_1 sse4_2 ssse3 \
        avx avx2 bmi1 bmi2 f16c fma abm movbe xsave; do
        [[ " $flags " == *" $feature "* ]] || return 1
    done
}

# GPU and compute feature detection
is_nvidia() {
    local nvidiaGPU=$(lspci | grep -i 'nvidia')
    if [[ -n "$nvidiaGPU" ]]; then
        return 0
    else
        return 1
    fi
}

# NVIDIA driver branch selection.
# Driver branches dropped older GPU families over time: the 590+ (current)
# branch supports Turing and newer, the 580 branch is the last with Maxwell,
# Pascal and Volta support, and the 470 branch is the last with Fermi and
# Kepler (including the GTX 750/750 Ti, which are Maxwell GM107 cards despite
# being marketed next to Kepler). Consumer GeForce, Quadro/NVS and Tesla/data
# center cards share the PCI ID ranges below, which are derived from the PCI
# ID database (10de device IDs) and grouped per GPU family.
#
# Prints the GPU family of a 10de device ID: fermi_kepler,
# maxwell_pascal_volta, turing_ampere, ada_plus or unsupported.
_nvidia_gpu_family() {
    local id=$((16#${1#0x}))
    if (( (id >= 0x06c0 && id <= 0x06df) || (id >= 0x0be5 && id <= 0x0bee) ||
          (id >= 0x0dc0 && id <= 0x0f06) || (id >= 0x0fc0 && id <= 0x109b) ||
          (id >= 0x1140 && id <= 0x130b) )); then
        echo fermi_kepler
    elif (( (id >= 0x0fb0 && id <= 0x0fbc) || (id >= 0x10ef && id <= 0x10f1) ||
            (id >= 0x1340 && id <= 0x17fd) || (id >= 0x1b00 && id <= 0x1df6) )); then
        echo maxwell_pascal_volta
    elif (( (id >= 0x10f7 && id <= 0x10fa) || (id >= 0x1ad6 && id <= 0x1af1) ||
            (id >= 0x1e02 && id <= 0x2291) || (id >= 0x2414 && id <= 0x25fb) )); then
        echo turing_ampere
    elif (( (id >= 0x22a3 && id <= 0x23f0) || (id >= 0x2681 && id <= 0x3340) )); then
        echo ada_plus
    elif (( (id >= 0x0008 && id <= 0x065f) || (id >= 0x06e0 && id <= 0x0be2) ||
            (id >= 0x0ca0 && id <= 0x0d9d) || (id >= 0x10c0 && id <= 0x10d8) )); then
        echo unsupported
    # IDs outside the known ranges belong to unallocated blocks (non-GPU
    # functions are filtered by PCI class before this point), so fall back to
    # the closest family by device ID block.
    elif (( id >= 0x1e00 )); then
        echo ada_plus
    elif (( id >= 0x1340 )); then
        echo maxwell_pascal_volta
    elif (( id >= 0x06c0 )); then
        echo fermi_kepler
    else
        echo unsupported
    fi
}

# Whether a GPU family is supported by a driver branch. Older branches still
# carry the newer families released before they went legacy, which lets mixed
# systems share one branch.
_nvidia_family_supports_branch() {
    case "$1:$2" in
        fermi_kepler:470) return 0 ;;
        maxwell_pascal_volta:580|maxwell_pascal_volta:470) return 0 ;;
        turing_ampere:latest|turing_ampere:580|turing_ampere:470) return 0 ;;
        ada_plus:latest|ada_plus:580) return 0 ;;
    esac
    return 1
}

# Prints the driver branch (latest, 580 or 470) that supports every NVIDIA
# display GPU in the system, preferring the newest branch, or "unsupported"
# when no single branch covers them all.
nvidia_driver_branch() {
    local sysfs_path="${1:-/sys/bus/pci/devices}"
    local dev id family branch chosen
    local -a ids=() families=()
    for dev in "$sysfs_path"/*; do
        [[ -r "$dev/vendor" && -r "$dev/device" && -r "$dev/class" ]] || continue
        [[ "$(<"$dev/vendor")" == "0x10de" ]] || continue
        [[ "$(<"$dev/class")" == 0x03* ]] || continue
        ids+=("$(<"$dev/device")")
    done
    # sysfs is always present; lspci only covers hosts where it is missing.
    if (( ${#ids[@]} == 0 )) && command -v lspci >/dev/null 2>&1; then
        mapfile -t ids < <(lspci -n -d 10de: 2>/dev/null |
            awk '$2 ~ /^03/ { split($3, a, ":"); print a[2] }')
    fi
    if (( ${#ids[@]} == 0 )); then
        echo unsupported
        return 0
    fi
    for id in "${ids[@]}"; do
        families+=("$(_nvidia_gpu_family "$id")")
    done
    for branch in latest 580 470; do
        chosen=$branch
        for family in "${families[@]}"; do
            if ! _nvidia_family_supports_branch "$family" "$branch"; then
                chosen=""
                break
            fi
        done
        if [[ -n "$chosen" ]]; then
            echo "$chosen"
            return 0
        fi
    done
    echo unsupported
}

is_intel() {
    local dev modalias
    unset intel_arc INTEL_XE_SYSFS
    for dev in /sys/bus/pci/devices/*; do
        [[ -r "$dev/vendor" && -r "$dev/class" && -r "$dev/modalias" ]] || continue
        [[ "$(<"$dev/vendor")" == "0x8086" ]] || continue
        [[ "$(<"$dev/class")" == 0x03* ]] || continue
        intelGPU="yes"
        modalias=$(<"$dev/modalias")
        # Check whether the currently installed kernel's xe module explicitly supports this PCI device, fixes #1069
        if modprobe -R "$modalias" 2>/dev/null | grep -qx 'xe'; then
            intel_arc="yes"
            INTEL_XE_SYSFS="$dev"
        fi
    done
    [[ -n "$intelGPU" ]]
}
is_icr_capable() {
    is_intel || return 1
    [[ -n "$intel_arc" ]] || return 1
}

is_amd() {
    local amdGPU
    amdGPU=$(lspci | grep -Ei 'vga|3d|display' | grep -Ei 'amd|radeon')
    [[ -n "$amdGPU" ]]
}
# GCN/Polaris/Vega PCI IDs from Linux amdgpu_drv.c (2026-10-09).
# https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c
# LinuxToys policy, not an official ROCm support matrix. Keep both lists in sync.
amd_legacy_gpu() {
    local device_id="${1,,}"
    device_id="${device_id#0x}"
    case "$device_id" in
        # TAHITI
        6780|6784|6788|678a|6790|6791|6792|6798|\
        6799|679a|679b|679e|679f)
            return 0 ;;
        # PITCAIRN
        6800|6801|6802|6806|6808|6809|6810|6811|\
        6816|6817|6818|6819)
            return 0 ;;
        # OLAND
        6600|6601|6602|6603|6604|6605|6606|6607|\
        6608|6610|6611|6613|6617|6620|6621|6623|\
        6631)
            return 0 ;;
        # VERDE
        6820|6821|6822|6823|6824|6825|6826|6827|\
        6828|6829|682a|682b|682c|682d|682f|6830|\
        6831|6835|6837|6838|6839|683b|683d|683f)
            return 0 ;;
        # HAINAN
        6660|6663|6664|6665|6667|666f)
            return 0 ;;
        # KAVERI
        1304|1305|1306|1307|1309|130a|130b|130c|\
        130d|130e|130f|1310|1311|1312|1313|1315|\
        1316|1317|1318|131b|131c|131d)
            return 0 ;;
        # BONAIRE
        6640|6641|6646|6647|6649|664d|6650|6651|\
        6658|665c|665d|665f)
            return 0 ;;
        # HAWAII
        67a0|67a1|67a2|67a8|67a9|67aa|67b0|67b1|\
        67b8|67b9|67ba|67be)
            return 0 ;;
        # KABINI
        9830|9831|9832|9833|9834|9835|9836|9837|\
        9838|9839|983a|983b|983c|983d|983e|983f)
            return 0 ;;
        # MULLINS
        9850|9851|9852|9853|9854|9855|9856|9857|\
        9858|9859|985a|985b|985c|985d|985e|985f)
            return 0 ;;
        # TOPAZ
        6900|6901|6902|6903|6907)
            return 0 ;;
        # TONGA
        6920|6921|6928|6929|692b|692f|6930|6938|\
        6939|693b)
            return 0 ;;
        # FIJI
        7300|730f)
            return 0 ;;
        # CARRIZO
        9870|9874|9875|9876|9877)
            return 0 ;;
        # STONEY
        98e4)
            return 0 ;;
        # POLARIS11
        67e0|67e3|67e8|67eb|67ef|67ff|67e1|67e7|\
        67e9)
            return 0 ;;
        # POLARIS10
        67c0|67c1|67c2|67c4|67c7|67d0|67d4|67df|\
        67c8|67c9|67ca|67cc|67cf|6fdf)
            return 0 ;;
        # POLARIS12
        6980|6981|6985|6986|6987|698f|6995|6997|\
        699f)
            return 0 ;;
        # VEGAM
        694c|694e|694f)
            return 0 ;;
        # VEGA10
        6860|6861|6862|6863|6864|6867|6868|6869|\
        686a|686b|686c|686d|686e|686f|687f)
            return 0 ;;
        # VEGA12
        69a0|69a1|69a2|69a3|69af)
            return 0 ;;
        # VEGA20
        66a0|66a1|66a2|66a3|66a4|66a7|66af)
            return 0 ;;
        # RAVEN
        15dd|15d8)
            return 0 ;;
        # RENOIR
        15e7|1636|1638|164c)
            return 0 ;;
    esac
    return 1
}

amd_rocm_dgpu() {
    local dev drm vram device_id
    for dev in /sys/bus/pci/devices/*; do
        [[ -r "$dev/vendor" && -r "$dev/class" && -r "$dev/device" ]] || continue
        [[ "$(<"$dev/vendor")" == "0x1002" ]] || continue
        [[ "$(<"$dev/class")" == 0x03* ]] || continue
        device_id=$(<"$dev/device")
        amd_legacy_gpu "$device_id" && continue
        for drm in "$dev"/drm/card*; do
            [[ -r "$drm/device/mem_info_vram_total" ]] || continue
            vram=$(<"$drm/device/mem_info_vram_total")
            [[ "$vram" =~ ^[0-9]+$ ]] || continue
            if (( vram >= 2073741824 )); then
                return 0
            fi
        done
    done
    return 1
}

# Require an unblocked AMD GPU before applying the existing CPU-name APU heuristic.
amd_rocm_apu() {
    local dev device_id
    rocm_apu || return 1
    for dev in /sys/bus/pci/devices/*; do
        [[ -r "$dev/vendor" && -r "$dev/class" && -r "$dev/device" ]] || continue
        [[ "$(<"$dev/vendor")" == "0x1002" ]] || continue
        [[ "$(<"$dev/class")" == 0x03* ]] || continue
        device_id=$(<"$dev/device")
        amd_legacy_gpu "$device_id" || return 0
    done
    return 1
}

rocm_apu() {
    local cpu model
    cpu=$(awk -F ': ' '/model name/ {print $2; exit}' /proc/cpuinfo)
    [[ "$cpu" == *"AMD Ryzen"* ]] || return 1
    if [[ "$cpu" == *"Ryzen AI "* ]]; then
        return 0
    fi
    if [[ "$cpu" =~ Ryzen[[:space:]].*([0-9]{4}) ]]; then
        model="${BASH_REMATCH[1]}"
        if (( 10#$model >= 8000 )); then
            case "$cpu" in
                *U*|*H*)
                    return 0
                    ;;
            esac
        fi
    fi
    return 1
}
is_rocm_capable() {
    is_amd || return 1
    { amd_rocm_dgpu || amd_rocm_apu; }
}

# Polaris 10/11/12/22, Vega 10 (56/64), Vega 20 (Radeon VII); mirror compat.py.
amd_rusticl_gpu() {
    local device_id="${1,,}"
    case "$device_id" in
        0x67e0|0x67e3|0x67e8|0x67eb|0x67ef|0x67ff|0x67e1|0x67e7|\
        0x67e9|0x67c0|0x67c1|0x67c2|0x67c4|0x67c7|0x67d0|0x67d4|\
        0x67df|0x67c8|0x67c9|0x67ca|0x67cc|0x67cf|0x6fdf|0x6980|\
        0x6981|0x6985|0x6986|0x6987|0x698f|0x6995|0x6997|0x699f|\
        0x694c|0x694e|0x694f|0x6860|0x6861|0x6862|0x6863|0x6864|\
        0x6867|0x6868|0x6869|0x686a|0x686b|0x686c|0x686d|0x686e|\
        0x686f|0x687f|0x66a0|0x66a1|0x66a2|0x66a3|0x66a4|0x66a7|\
        0x66af)
            return 0 ;;
    esac
    return 1
}
is_rusticl_capable() {
    local dev device_id
    for dev in /sys/bus/pci/devices/*; do
        [[ -r "$dev/vendor" && -r "$dev/class" && -r "$dev/device" ]] || continue
        [[ "$(<"$dev/vendor")" == "0x1002" ]] || continue
        [[ "$(<"$dev/class")" == 0x03* ]] || continue
        device_id=$(<"$dev/device")
        amd_rusticl_gpu "$device_id" && return 0
    done
    return 1
}

# other features and quirks
has_rebar() {
    local pci size unit
    while read -r pci; do
        while read -r size unit; do
            case "$unit" in
                GB)
                    return 0
                    ;;
                MB)
                    (( size > 256 )) && return 0
                    ;;
            esac
        done < <(
            sudo_ lspci -vv -s "$pci" 2>/dev/null |
            sed -nE 's/.*current size: ([0-9]+)(MB|GB).*/\1 \2/p'
        )
    done < <(
        lspci -D |
        awk '/VGA compatible controller|3D controller/ {print $1}'
    )
    return 1
}
is_hybridgpu() {
    if is_nvidia && ( is_intel || is_amd ); then
        return 0
    else
        return 1
    fi
}

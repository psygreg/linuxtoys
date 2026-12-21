#!/usr/bin/env bash
# LinuxToys: expose the host's 32-bit graphics/compute drivers to Nix
# applications at /run/opengl-driver-32.
#
# NixOS builds two driver environments, /run/opengl-driver (64-bit) and
# /run/opengl-driver-32 (32-bit). On non-NixOS systems LinuxToys uses Home
# Manager for the 64-bit side; this helper supplies the missing 32-bit side
# from the host driver stack, so 32-bit Wine/Proton applications see the same
# kernel-matched drivers as 64-bit ones.
#
# The bundle is copied and rewritten because a tree of symlinks into /usr
# disappears inside Nix buildFHSEnv wrappers (they bind /run but replace /usr).
# It is bind-mounted read-only by a systemd service, and rebuilt when the host
# driver files change.
#
# This helper never exports driver paths into the host environment. Nix
# binaries already carry /run/opengl-driver and /run/opengl-driver-32 in their
# RUNPATH, and libglvnd/vulkan-loader look there for vendor and ICD files.
# Injecting those paths into /etc/environment or /etc/profile.d would make the
# host's own applications (KWin, Xwayland, ...) load the Nix driver copies, which
# breaks NVIDIA compositors in particular. Older LinuxToys versions did that;
# setup, refresh and remove now clean those legacy exports up.
#
# Nix's libgbm loads its backend from the NixOS-style lib/gbm directory, so the
# 32-bit bundle carries the host's dri_gbm.so alongside the DRI drivers. Without
# it, 32-bit Nix Chromium/Electron applications log MESA-LOADER failures and
# fall back to software rendering.
#
# The host VA-API/VDPAU *loaders* are deliberately not bundled. nixpkgs patches
# the Nix libva/libvdpau to search the NixOS driver paths in this tree; a host
# loader with the same SONAME would shadow that copy through addDriverRunpath
# and look in the distribution's driver directories, where host-only driver
# dependencies (for example iHD's libigdgmm) are invisible to the Nix loader.
# That silently disables hardware encoding in OBS, GStreamer and FFmpeg. Only
# the drivers under lib/dri and lib/vdpau are copied.
#
# This is a standalone helper, not a sourceable library. It lives under libs/
# (like gregos.bash) because it is an internal part of the Nix subsystem, not a
# catalog entry.

set -euo pipefail

# This helper creates system-wide state that the desktop user must read (the
# bundle contents, the installed copy and the service). LinuxToys releases
# before the polkit broker child-umask fix inherited the broker's 0077 umask,
# leaving those paths root-only; the unprivileged readiness check then failed
# even though the GPU stack was installed. Keep the ordinary system umask here
# so every caller (broker, sudo, boot service) produces the same layout.
umask 022

# Run through sudo may reset PATH to the privileged default; make the host
# locations explicit so tools installed by LinuxToys are found regardless of
# the caller's user/Nix profile. A user-profile-only jq is not usable here.
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}"
export PATH

bundle_root="${LINUXTOYS_NIX_GPU32_BUNDLE:-/var/lib/linuxtoys/nix-graphics-32}"
runtime="${LINUXTOYS_NIX_GPU32_RUNTIME:-/run/opengl-driver-32}"
service_name=linuxtoys-nix-graphics.service
service_path="${LINUXTOYS_NIX_GPU32_SERVICE:-/etc/systemd/system/${service_name}}"
# /usr is read-only on rpm-ostree systems, and newer atomic images may expose a
# plain read-only /usr/local instead of the legacy /var/usrlocal symlink. Keep
# the executable in LinuxToys' writable state directory; the old location stays
# readable for installations created by earlier releases.
script_path="${LINUXTOYS_NIX_GPU32_SCRIPT:-/var/lib/linuxtoys/nix-gpu32}"
legacy_script_path="${LINUXTOYS_NIX_GPU32_LEGACY_SCRIPT:-/usr/local/lib/linuxtoys/nix-gpu32}"
environment_file="${LINUXTOYS_NIX_GPU32_ENVIRONMENT:-/etc/environment}"
env_dir="${LINUXTOYS_NIX_GPU32_ENV_DIR:-/etc/environment.d}"
profile_file="${LINUXTOYS_NIX_GPU32_PROFILE:-/etc/profile.d/90-linuxtoys-nix-graphics.sh}"
vulkan_icd_dir="${LINUXTOYS_NIX_GPU32_VULKAN_ICD_DIR:-/usr/share/vulkan/icd.d}"
# Bump when the bundle layout changes so existing installations rebuild.
bundle_format=6

case "${runtime}" in
    /run/?*|/tmp/?*) ;;
    *)
        printf 'refusing unsafe runtime path: %s\n' "${runtime}" >&2
        exit 1
        ;;
esac

say() {
    printf '%s\n' "$*"
}

warn() {
    printf '%s\n' "$*" >&2
}

require_root() {
    if [ "${LINUXTOYS_NIX_GPU32_ALLOW_UNPRIVILEGED:-0}" = "1" ]; then
        return 0
    fi
    if [ "$(id -u)" -ne 0 ]; then
        warn "This helper must run as root (LinuxToys uses sudo for it)."
        exit 1
    fi
}

tools_ready() {
    local missing=() tool
    for tool in patchelf readelf jq awk; do
        command -v "${tool}" >/dev/null 2>&1 || missing+=("${tool}")
    done
    if ((${#missing[@]})); then
        warn "Missing graphics bundle tools: ${missing[*]}"
        warn "Install patchelf, binutils, jq and gawk, then retry."
        return 1
    fi
}

lib_dirs32() {
    local dir
    for dir in \
        /usr/lib/i386-linux-gnu /lib/i386-linux-gnu \
        /usr/lib32 /lib32 \
        /usr/lib /lib; do
        [ -d "${dir}" ] && printf '%s\n' "${dir}"
    done
}

dri_dirs32() {
    local dir
    for dir in \
        /usr/lib/i386-linux-gnu/dri /lib/i386-linux-gnu/dri \
        /usr/lib32/dri /lib32/dri \
        /usr/lib/dri /lib/dri; do
        [ -d "${dir}" ] && printf '%s\n' "${dir}"
    done
}

gbm_dirs32() {
    local dir
    for dir in \
        /usr/lib/i386-linux-gnu/gbm /lib/i386-linux-gnu/gbm \
        /usr/lib32/gbm /lib32/gbm \
        /usr/lib/gbm /lib/gbm; do
        [ -d "${dir}" ] && printf '%s\n' "${dir}"
    done
}

vdpau_dirs32() {
    local dir
    for dir in \
        /usr/lib/i386-linux-gnu/vdpau /lib/i386-linux-gnu/vdpau \
        /usr/lib32/vdpau /lib32/vdpau \
        /usr/lib/vdpau /lib/vdpau; do
        [ -d "${dir}" ] && printf '%s\n' "${dir}"
    done
}

elf_bits() {
    local path="$1" class
    class="$(LC_ALL=C readelf -h "${path}" 2>/dev/null \
        | awk -F: '/Class:/ { gsub(/ /, "", $2); print $2; exit }')"
    case "${class}" in
        ELF64) printf '%s\n' 64 ;;
        ELF32) printf '%s\n' 32 ;;
    esac
}

# Print the exact DT_NEEDED names. Mesa builds may carry spaces in the version
# component (PikaOS names its stable build "… - PikaOS YellowBirb Mesa Stable",
# producing libgallium-<version> - PikaOS YellowBirb Mesa Stable.so), so taking
# awk's last field would truncate the name to "Stable.so" and break the closure.
needed_libs() {
    LC_ALL=C readelf -d "$1" 2>/dev/null \
        | sed -n 's/.*(NEEDED).*\[\(.*\)\].*/\1/p'
}

has_host_32bit_driver() {
    local dir file
    while IFS= read -r dir; do
        for file in "${dir}"/libvulkan_*.so* "${dir}"/libGLX_*.so* "${dir}"/libEGL_*.so*; do
            [ -e "${file}" ] || continue
            [ "$(elf_bits "${file}")" = "32" ] && return 0
        done
    done < <(lib_dirs32)
    for file in /usr/share/vulkan/icd.d/*.i686.json /usr/share/vulkan/icd.d/*.x86.json; do
        [ -e "${file}" ] && return 0
    done
    return 1
}

supported() {
    [ "$(uname -m)" = "x86_64" ] || return 1
    has_host_32bit_driver
}

host_fingerprint() {
    local dir file
    {
        while IFS= read -r dir; do
            [ -d "${dir}" ] || continue
            find "${dir}" -maxdepth 1 \( -type f -o -type l \) \
                \( -name 'libGLX_*' -o -name 'libEGL_*' -o -name 'libGLESv1_CM_*' \
                   -o -name 'libGLESv2_*' -o -name 'libglapi.so*' -o -name 'libgallium*' \
                   -o -name 'libvulkan_*' -o -name 'libVkLayer_*' -o -name 'libvdpau_*.so*' \
                   -o -name 'libnvidia-*' -o -name 'libcuda*' -o -name 'libnvcuvid*' \
                   -o -name 'libnvoptix*' -o -name 'libcudadebugger*' -o -name 'libnvEncode*' \
                   -o -name 'libhsa-runtime64*' -o -name 'libamdhip64*' -o -name 'libroc*' \
                   -o -name 'libmiopen*' -o -name 'libhip*' -o -name 'libze_*' \
                   -o -name 'libRusticlOpenCL*' -o -name 'libigdrcl*' -o -name 'libnvidia-opencl*' \) \
                2>/dev/null | sort | while IFS= read -r file; do
                    [ -e "${file}" ] || continue
                    stat -Lc '%n %s %Y' "${file}" 2>/dev/null || true
                done
        done < <(lib_dirs32)
        while IFS= read -r dir; do
            [ -d "${dir}" ] || continue
            find "${dir}" -maxdepth 1 \( -type f -o -type l \) -name '*.so' 2>/dev/null | sort \
                | while IFS= read -r file; do
                    [ -e "${file}" ] || continue
                    stat -Lc '%n %s %Y' "${file}" 2>/dev/null || true
                done
        done < <(dri_dirs32)
        while IFS= read -r dir; do
            [ -d "${dir}" ] || continue
            find "${dir}" -maxdepth 1 \( -type f -o -type l \) -name '*.so*' 2>/dev/null | sort \
                | while IFS= read -r file; do
                    [ -e "${file}" ] || continue
                    stat -Lc '%n %s %Y' "${file}" 2>/dev/null || true
                done
        done < <(gbm_dirs32)
        while IFS= read -r dir; do
            [ -d "${dir}" ] || continue
            find "${dir}" -maxdepth 1 \( -type f -o -type l \) -name '*.so*' 2>/dev/null | sort \
                | while IFS= read -r file; do
                    [ -e "${file}" ] || continue
                    stat -Lc '%n %s %Y' "${file}" 2>/dev/null || true
                done
        done < <(vdpau_dirs32)
        for dir in \
            /usr/share/vulkan/icd.d \
            /usr/share/glvnd/egl_vendor.d \
            /usr/share/egl/egl_external_platform.d \
            /etc/OpenCL/vendors /usr/share/OpenCL/vendors; do
            [ -d "${dir}" ] || continue
            find "${dir}" -maxdepth 1 -type f 2>/dev/null | sort \
                | while IFS= read -r file; do
                    stat -Lc '%n %s %Y' "${file}" 2>/dev/null || true
                done
        done
    } | sha256sum | awk '{print $1}'
}

build_bundle() {
    local fingerprint="$1"
    local -a lib_dirs=()
    local -a dri_dirs=()
    local -a gbm_dirs=()
    local -a vdpau_dirs=()
    local lib_dir dri_dir gbm_dir vdpau_dir src base lib resolved real first rel
    local -A added=()
    local -A canonical=()
    local -a libs=()
    local -a missing=()
    local -a queue=()
    local rpath="${runtime}/lib:${runtime}/lib/dri:\$ORIGIN"
    local core_lib_re loader_lib_re nix_loader_lib_re image_glibc host_glibc newest
    local vulkan_icds opencl_vendors icd_name
    local required arch

    mapfile -t lib_dirs < <(lib_dirs32)
    mapfile -t dri_dirs < <(dri_dirs32)
    mapfile -t gbm_dirs < <(gbm_dirs32)
    mapfile -t vdpau_dirs < <(vdpau_dirs32)
    ((${#lib_dirs[@]})) || {
        warn "No 32-bit library directory found."
        return 1
    }

    # Anchor each glibc SONAME: broad libc*/libm* prefixes would swallow real
    # dependencies such as libmount, libcairo and libcrypto, letting Nix apps
    # mix host libraries into their runtime.
    core_lib_re='^(libc|libm|libpthread|libdl|librt|libutil|libresolv|libanl|libnsl|libmvec)\.so|^libnss_.*\.so|^ld-linux.*\.so'
    loader_lib_re='^(libGL|libEGL|libGLESv1_CM|libGLESv2|libGLX|libGLdispatch|libOpenCL|libvulkan)\.so'
    # The VA-API/VDPAU loaders come from the Nix application's closure. Pulling
    # a host loader in as a driver dependency would shadow that copy and
    # reintroduce the host driver-path problem add_lib filters out.
    nix_loader_lib_re='^lib(va|vdpau)[._-]'
    image_glibc="$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print $2}' || true)"

    rm -rf "${bundle_root}"
    install -d "${bundle_root}/lib" "${bundle_root}/lib/dri" \
        "${bundle_root}/lib/gbm" "${bundle_root}/share"

    resolve_host_lib() {
        local name="$1" dir found
        if [[ "${name}" = /* ]]; then
            if [ -e "${name}" ] && [ "$(elf_bits "${name}")" = "32" ]; then
                printf '%s\n' "${name}"
                return 0
            fi
            name="$(basename "${name}")"
        fi
        for dir in "${lib_dirs[@]}"; do
            if [ -e "${dir}/${name}" ] && [ "$(elf_bits "${dir}/${name}")" = "32" ]; then
                printf '%s\n' "${dir}/${name}"
                return 0
            fi
        done
        # ldconfig separates the soname from " (libc6)" with a space, and the
        # soname itself may contain spaces, so match the full literal name
        # instead of comparing only the first field.
        while IFS= read -r found; do
            if [ -e "${found}" ] && [ "$(elf_bits "${found}")" = "32" ]; then
                printf '%s\n' "${found}"
                return 0
            fi
        done < <(ldconfig -p 2>/dev/null \
            | awk -v name="${name}" 'index($0, name " (") { sub(/^.*=> /, ""); print }')
        return 1
    }

    add_lib() {
        local source="$1" destdir="${2:-lib}"
        if [ -L "${source}" ] && [ ! -e "${source}" ]; then
            return 0
        fi
        [ -e "${source}" ] || [ -L "${source}" ] || return 0
        [ "$(elf_bits "${source}")" = "32" ] || return 0
        base="$(basename "${source}")"
        rel="${destdir}/${base}"
        # Container-runtime integration or the nvidia-settings GTK plugin is
        # not a graphics/compute driver. The GTK plugin would pull the host
        # GTK/GLib/GIO stack into /run/opengl-driver-32/lib, where Nix apps can
        # pick it up through addDriverRunpath's LD_LIBRARY_PATH entry.
        case "${base}" in
            libnvidia-container*|libnvidia-gtk3.so*) return 0 ;;
        esac
        # The VA-API/VDPAU loaders are not drivers. nixpkgs builds its libva
        # and libvdpau to search the NixOS driver paths in this bundle; a host
        # loader with the same SONAME shadows that copy through
        # addDriverRunpath's /run/opengl-driver-32/lib entry and then looks in
        # the distribution's own driver directories. Those host drivers cannot
        # resolve host-only dependencies (for example iHD's libigdgmm) through
        # the Nix loader, so hardware encoding silently disappears. Copy the
        # drivers only and let the Nix application's closure provide the
        # loaders. VDPAU drivers under lib/vdpau keep their libvdpau_* names.
        if [ "${destdir}" = "lib" ]; then
            case "${base}" in
                libva.so*|libva-*.so*|libvdpau.so*) return 0 ;;
            esac
        fi
        [ -n "${added[${rel}]:-}" ] && return 0
        added["${rel}"]=1
        libs+=("${rel}")
        install -d "$(dirname "${bundle_root}/${rel}")"
        real="$(readlink -f "${source}")"
        first="${canonical[${real}]:-}"
        if [ -n "${first}" ] && [ -e "${bundle_root}/${first}" ]; then
            ln -f "${bundle_root}/${first}" "${bundle_root}/${rel}"
            return 0
        fi
        canonical["${real}"]="${rel}"
        cp -L --preserve=mode,timestamps "${source}" "${bundle_root}/${rel}"
        patchelf --set-rpath "${rpath}" "${bundle_root}/${rel}"
    }

    add_glob() {
        local dir="$1" destdir="$2" pattern file
        shift 2
        [ -d "${dir}" ] || return 0
        for pattern in "$@"; do
            for file in "${dir}"/${pattern}; do
                [ -e "${file}" ] || [ -L "${file}" ] || continue
                add_lib "${file}" "${destdir}"
            done
        done
    }

    for lib_dir in "${lib_dirs[@]}"; do
        # Mesa/OpenGL/EGL/GLES and Vulkan vendor libraries. The glvnd and
        # Vulkan loaders themselves are intentionally not copied: Nix
        # applications must keep their own libGL/libEGL/libvulkan from the Nix
        # store. VA-API/VDPAU loaders are likewise left to the Nix closure;
        # the drivers under lib/dri and lib/vdpau are copied below.
        add_glob "${lib_dir}" lib \
            'libGLX_*.so*' 'libEGL_*.so*' 'libGLESv1_CM_*.so*' 'libGLESv2_*.so*' \
            'libglapi.so*' 'libvulkan_*.so*'
        add_glob "${lib_dir}" lib 'libVkLayer_*.so*'
        add_glob "${lib_dir}" lib \
            'libnvidia-*.so*' 'libcuda*.so*' 'libnvcuvid*.so*' 'libnvoptix*.so*' \
            'libcudadebugger*.so*' 'libnvEncode*.so*'
        add_glob "${lib_dir}" lib \
            'libhsa-runtime64.so*' 'libamdhip64.so*' 'librocblas*.so*' \
            'librocsolver*.so*' 'librocfft*.so*' 'libmiopen*.so*' 'libhip*.so*' \
            'libze_*.so*' 'libRusticlOpenCL.so*' 'libigdrcl.so*' 'libnvidia-opencl.so*'
    done
    for dri_dir in "${dri_dirs[@]}"; do
        add_glob "${dri_dir}" lib/dri '*.so'
    done
    for gbm_dir in "${gbm_dirs[@]}"; do
        add_glob "${gbm_dir}" lib/gbm '*.so*'
    done
    for vdpau_dir in "${vdpau_dirs[@]}"; do
        add_glob "${vdpau_dir}" lib/vdpau '*.so*'
    done
    [ -d /opt/rocm/lib ] && add_glob /opt/rocm/lib lib 'lib*.so*'

    rewrite_json() {
        local source="$1" output="$2" field="$3" needed="$4"
        local library resolved base
        library="$(jq -r "${field} // empty" "${source}")"
        [ -n "${library}" ] && [ "${library}" != "null" ] || return 0
        library="${library//\$\{LIB\}/lib}"
        library="${library//\$LIB/lib}"
        resolved="$(resolve_host_lib "${library}" || true)"
        if [ -z "${resolved}" ]; then
            [ "${needed}" = "1" ] && missing+=("${library} (library_path in ${source})")
            return 0
        fi
        base="$(basename "${resolved}")"
        add_lib "${resolved}" lib
        install -d "$(dirname "${output}")"
        jq --arg path "${runtime}/lib/${base}" "${field} = \$path" "${source}" > "${output}"
    }

    for src in "${vulkan_icd_dir}"/*.json; do
        [ -e "${src}" ] || continue
        base="$(basename "${src}")"
        case "${base}" in
            *.i686.json|*.x86.json) arch=32 ;;
            *.x86_64.json|*.amd64.json) arch=64 ;;
            *) arch=0 ;;
        esac
        [ "${arch}" -ne 0 ] && [ "${arch}" -ne 32 ] && continue
        required=0
        [ "${arch}" -eq 32 ] && required=1
        rewrite_json "${src}" "${bundle_root}/share/vulkan/icd.d/${base}" \
            '.ICD.library_path' "${required}"
    done
    for src in /usr/share/glvnd/egl_vendor.d/*.json; do
        [ -e "${src}" ] || continue
        rewrite_json "${src}" "${bundle_root}/share/glvnd/egl_vendor.d/$(basename "${src}")" \
            '.ICD.library_path' 0
    done
    for src in /usr/share/egl/egl_external_platform.d/*.json; do
        [ -e "${src}" ] || continue
        rewrite_json "${src}" "${bundle_root}/share/egl/egl_external_platform.d/$(basename "${src}")" \
            '.ICD.library_path' 0
    done
    for icd_dir in /etc/OpenCL/vendors /usr/share/OpenCL/vendors; do
        for src in "${icd_dir}"/*.icd; do
            [ -e "${src}" ] || continue
            lib="$(head -n1 "${src}" | tr -d '[:space:]')"
            [ -n "${lib}" ] || continue
            lib="${lib//\$\{LIB\}/lib}"
            lib="${lib//\$LIB/lib}"
            resolved="$(resolve_host_lib "${lib}" || true)"
            [ -n "${resolved}" ] || continue
            base="$(basename "${resolved}")"
            add_lib "${resolved}" lib
            icd_name="$(basename "${src}")"
            # Nix's ocl-icd is built with a custom vendor directory of
            # /run/opengl-driver-32/etc/OpenCL/vendors. Keep the share copy too
            # for loaders that scan XDG data directories.
            install -d "${bundle_root}/etc/OpenCL/vendors" \
                "${bundle_root}/share/OpenCL/vendors"
            printf '%s\n' "${runtime}/lib/${base}" \
                > "${bundle_root}/etc/OpenCL/vendors/${icd_name}"
            cp -f -- "${bundle_root}/etc/OpenCL/vendors/${icd_name}" \
                "${bundle_root}/share/OpenCL/vendors/${icd_name}"
        done
    done

    queue=("${libs[@]}")
    while ((${#queue[@]})); do
        rel="${queue[0]}"
        queue=("${queue[@]:1}")
        while IFS= read -r needed; do
            [ -n "${needed}" ] || continue
            if [[ "${needed}" =~ ${core_lib_re} || "${needed}" =~ ${loader_lib_re} \
                || "${needed}" =~ ${nix_loader_lib_re} ]]; then
                continue
            fi
            resolved="$(resolve_host_lib "${needed}" || true)"
            if [ -z "${resolved}" ]; then
                missing+=("${needed} (needed by ${rel})")
                continue
            fi
            before=${#libs[@]}
            add_lib "${resolved}" lib
            if (( ${#libs[@]} > before )); then
                queue+=("lib/${resolved##*/}")
            fi
        done < <(needed_libs "${bundle_root}/${rel}")
    done

    if ((${#libs[@]} == 0)); then
        warn "No 32-bit graphics libraries were found."
        return 1
    fi
    if ((${#missing[@]})); then
        printf '32-bit host graphics dependency closure is incomplete:\n' >&2
        printf '  %s\n' "${missing[@]}" >&2
        return 1
    fi

    if [ -n "${image_glibc}" ]; then
        for rel in "${libs[@]}"; do
            host_glibc="$(LC_ALL=C readelf --version-info "${bundle_root}/${rel}" 2>/dev/null \
                | grep -o 'GLIBC_2\.[0-9]*' \
                | sed 's/^GLIBC_//' \
                | sort -V \
                | tail -n1 || true)"
            [ -n "${host_glibc}" ] || continue
            newest="$(printf '%s\n%s\n' "${image_glibc}" "${host_glibc}" | sort -V | tail -n1)"
            if [ "${newest}" != "${image_glibc}" ]; then
                warn "${rel} requires GLIBC_${host_glibc}, but the host provides ${image_glibc}"
                return 1
            fi
        done
    fi

    printf '%s\n' "${libs[@]}" | sort -u > "${bundle_root}/libs.list"

    # The loaders must stay out even if a future glob or DT_NEEDED chain adds
    # one back: only the Nix-provided libva/libvdpau know to look under this
    # tree.
    if grep -qE '^lib/(libva|libvdpau)[.-]' "${bundle_root}/libs.list"; then
        warn "Host VA-API/VDPAU loaders leaked into the 32-bit graphics bundle:"
        grep -E '^lib/(libva|libvdpau)[.-]' "${bundle_root}/libs.list" >&2 || true
        return 1
    fi

    if grep -qE '^lib/libnvidia-gtk3\.so' "${bundle_root}/libs.list"; then
        warn "nvidia-settings GTK plugin leaked into the 32-bit graphics bundle:"
        grep -E '^lib/libnvidia-gtk3\.so' "${bundle_root}/libs.list" >&2 || true
        return 1
    fi

    printf '%s\n' "${fingerprint}" > "${bundle_root}/.fingerprint"
    printf '%s\n' "${bundle_format}" > "${bundle_root}/.format"

    vulkan_icds="$(find "${bundle_root}/share/vulkan/icd.d" -maxdepth 1 -type f -name '*.json' 2>/dev/null | wc -l)" || vulkan_icds=0
    opencl_vendors="$(find "${bundle_root}/etc/OpenCL/vendors" -maxdepth 1 -type f -name '*.icd' 2>/dev/null | wc -l)" || opencl_vendors=0

    say "Built 32-bit host graphics bundle: ${#libs[@]} libraries, ${vulkan_icds} Vulkan ICDs, ${opencl_vendors} OpenCL ICDs"
}

mount_bundle() {
    local rel
    if [ ! -r "${bundle_root}/libs.list" ]; then
        warn "32-bit host graphics bundle is missing: ${bundle_root}/libs.list"
        return 1
    fi
    while IFS= read -r rel; do
        [ -n "${rel}" ] || continue
        if [ ! -e "${bundle_root}/${rel}" ]; then
            warn "32-bit host graphics bundle file is missing: ${bundle_root}/${rel}"
            return 1
        fi
    done < "${bundle_root}/libs.list"

    if [ ! -L "${runtime}" ] && mountpoint -q "${runtime}" 2>/dev/null; then
        umount -l "${runtime}"
    fi
    rm -rf "${runtime}"
    install -d "${runtime}"
    mount --bind "${bundle_root}" "${runtime}"
    mount -o remount,bind,ro "${runtime}" \
        || warn "warning: could not remount ${runtime} read-only"
    say "Bind-mounted ${runtime} to ${bundle_root}"
}

cleanup_environment() {
    local python changed=0
    python="$(command -v python3)" || return 0

    # Older LinuxToys versions wrote the Nix driver paths into the global
    # environment. That makes host applications load Nix's driver copy (Mesa
    # only unless the NVIDIA integration is configured), which breaks KWin on
    # NVIDIA systems. Drop only the entries this helper owns; unrelated values
    # in the same variable are preserved.
    if [ -e "${environment_file}" ]; then
        changed="$("${python}" - "${environment_file}" <<'PY'
import os
import sys
import tempfile

path = sys.argv[1]
keys = {
    "LD_LIBRARY_PATH",
    "LIBGL_DRIVERS_PATH",
    "LIBVA_DRIVERS_PATH",
    "VDPAU_DRIVER_PATH",
    "VK_DRIVER_FILES",
    "VK_ICD_FILENAMES",
    "__EGL_VENDOR_LIBRARY_FILENAMES",
    "__EGL_EXTERNAL_PLATFORM_CONFIG_DIRS",
    "OCL_ICD_VENDORS",
}
prefix = "/run/opengl-driver"

try:
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
except OSError:
    raise SystemExit(0)

changed = False
out = []
for line in lines:
    stripped = line.lstrip()
    if stripped and not stripped.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        if key.strip() in keys:
            entries = [entry for entry in value.split(":") if entry]
            kept = [entry for entry in entries if not entry.startswith(prefix)]
            if len(kept) != len(entries):
                changed = True
            if kept:
                out.append(f"{key.strip()}={':'.join(kept)}")
            continue
    out.append(line)

if changed:
    directory = os.path.dirname(path) or "."
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, temporary = tempfile.mkstemp(prefix=".linuxtoys-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(out) + "\n")
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise

print("1" if changed else "0")
PY
)" || changed=0
    fi

    if [ -e "${env_dir}/90-linuxtoys-nix-graphics.conf" ] \
        || [ -e "${profile_file}" ]; then
        changed=1
    fi
    rm -f -- "${env_dir}/90-linuxtoys-nix-graphics.conf" "${profile_file}"
    rm -f -- "${environment_file}.linuxtoys-nix-graphics.bak"
    # Older bundles kept a now-unused env fragment next to libs.list.
    rm -f -- "${bundle_root}/env.vars"

    if [ "${changed}" = "1" ]; then
        say "Removed the legacy global Nix graphics environment overrides."
    fi
    return 0
}

# Repair permissions left by older releases whose privileged child inherited a
# restrictive umask. The bundle and the installed helper are consumed by the
# unprivileged desktop session (readiness checks and 32-bit Nix applications),
# so they must always be world-readable/traversable.
repair_permissions() {
    local path parent
    if [ -d "${bundle_root}" ]; then
        chmod -R a+rX "${bundle_root}" 2>/dev/null || true
    fi
    if [ -d "${runtime}" ]; then
        chmod 0755 "${runtime}" 2>/dev/null || true
    fi
    for path in "${script_path}" "${legacy_script_path}"; do
        [ -f "${path}" ] || continue
        chmod 0755 "${path}" 2>/dev/null || true
        parent="$(dirname "${path}")"
        # Old installs may have created both levels under a 0077 umask.
        chmod a+rx "${parent}" "$(dirname "${parent}")" 2>/dev/null || true
    done
    [ -f "${service_path}" ] && chmod 0644 "${service_path}" 2>/dev/null || true
    return 0
}

install_self() {
    local parent
    if [ "$(readlink -f "$0")" != "$(readlink -f "${script_path}")" ]; then
        install -d -m 0755 "$(dirname "${script_path}")"
        install -m 0755 "$0" "${script_path}"
    fi
    chmod 0755 "${script_path}" 2>/dev/null || true
    parent="$(dirname "${script_path}")"
    chmod a+rx "${parent}" "$(dirname "${parent}")" 2>/dev/null || true
}

# The script lives below /var/lib on current releases. Invoke it through bash:
# this works regardless of the state directory's SELinux label and keeps the
# unit valid when reading an older installation whose helper was executable.
service_script_ready() {
    local line path
    [ -r "${service_path}" ] || return 1
    while IFS= read -r line; do
        case "${line}" in
            ExecStart=*) ;;
            *) continue ;;
        esac
        for path in "${script_path}" "${legacy_script_path}"; do
            [ -f "${path}" ] || continue
            case "${line}" in
                *"${path}"*) return 0 ;;
            esac
        done
    done < "${service_path}"
    return 1
}

install_service() {
    local content
    content="$(cat <<EOF
[Unit]
Description=LinuxToys 32-bit host graphics drivers for Nix applications
DefaultDependencies=no
After=local-fs.target systemd-tmpfiles-setup.service
Wants=systemd-tmpfiles-setup.service
Before=display-manager.service

[Service]
Type=oneshot
ExecStart=/bin/bash ${script_path} refresh
ExecStop=-/usr/bin/umount -l ${runtime}
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
)"
    install -d -m 0755 "$(dirname "${service_path}")"
    if [ -f "${service_path}" ] \
        && [ "$(cat -- "${service_path}" 2>/dev/null)" = "${content}" ]; then
        chmod 0644 "${service_path}" 2>/dev/null || true
        return 0
    fi
    printf '%s\n' "${content}" > "${service_path}"
    chmod 0644 "${service_path}"
    systemctl daemon-reload 2>/dev/null || true
}

mount_ready() {
    mountpoint -q "${runtime}" 2>/dev/null \
        && [ -e "${runtime}/libs.list" ]
}

setup() {
    require_root
    repair_permissions
    cleanup_environment
    if ! supported; then
        say "No 32-bit host graphics drivers found; skipping the 32-bit bundle."
        return 0
    fi
    tools_ready
    install_self
    install_service
    local fingerprint
    fingerprint="$(host_fingerprint)"
    build_bundle "${fingerprint}"
    mount_bundle
    repair_permissions
    if command -v systemctl >/dev/null 2>&1; then
        systemctl enable "${service_name}" >/dev/null 2>&1 || true
        systemctl restart "${service_name}" || true
    fi
    say "32-bit Nix GPU support is ready."
}

refresh() {
    require_root
    # Repair the restrictive modes older privileged sessions left behind before
    # deciding whether the bundle is current; otherwise the root-run refresh
    # keeps a bundle the desktop user cannot read.
    repair_permissions
    # Clean the legacy host-wide environment even when this host no longer has
    # 32-bit drivers (the old setup may still have left the exports behind).
    cleanup_environment
    # Keep the installed copy current so the boot service also uses the new
    # bundle format and cleanup logic after a LinuxToys upgrade.
    install_self
    # Rewrite the unit so installations made by older releases move off
    # /usr/local (read-only on atomic systems) and keep the current command.
    install_service
    if ! supported; then
        return 0
    fi
    local fingerprint current current_format
    if tools_ready >/dev/null 2>&1; then
        fingerprint="$(host_fingerprint)"
        current="$(cat "${bundle_root}/.fingerprint" 2>/dev/null || true)"
        current_format="$(cat "${bundle_root}/.format" 2>/dev/null || true)"
        if [ ! -s "${bundle_root}/libs.list" ] \
            || [ "${fingerprint}" != "${current}" ] \
            || [ "${current_format}" != "${bundle_format}" ]; then
            build_bundle "${fingerprint}"
            mount_bundle
        elif ! mount_ready; then
            mount_bundle
        fi
        repair_permissions
    else
        if [ -s "${bundle_root}/libs.list" ]; then
            if [ "$(cat "${bundle_root}/.format" 2>/dev/null || true)" != "${bundle_format}" ]; then
                warn "32-bit graphics bundle format is outdated and the bundle tools are unavailable."
                return 1
            fi
            mount_ready || mount_bundle
            repair_permissions
        else
            warn "32-bit graphics bundle tools are unavailable and no existing bundle exists."
            return 1
        fi
    fi
}

status() {
    [ -s "${bundle_root}/libs.list" ] \
        && [ "$(cat "${bundle_root}/.format" 2>/dev/null || true)" = "${bundle_format}" ] \
        && service_script_ready \
        && mount_ready
}

remove() {
    require_root
    if command -v systemctl >/dev/null 2>&1; then
        systemctl disable --now "${service_name}" >/dev/null 2>&1 || true
    fi
    if [ ! -L "${runtime}" ] && mountpoint -q "${runtime}" 2>/dev/null; then
        umount -l "${runtime}" || true
    fi
    rm -rf "${runtime}" "${bundle_root}"
    rm -f "${service_path}" "${script_path}"
    # An immutable legacy copy under /usr/local must not block teardown.
    rm -f "${legacy_script_path}" 2>/dev/null || true
    cleanup_environment
    if command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload || true
    fi
    say "Removed the 32-bit Nix GPU bundle and service."
}

case "${1:-setup}" in
    supported) supported ;;
    status) status ;;
    repair-permissions)
        require_root
        repair_permissions
        ;;
    build)
        require_root
        supported || {
            say "No 32-bit host graphics drivers found; skipping the 32-bit bundle."
            exit 0
        }
        tools_ready
        build_bundle "$(host_fingerprint)"
        ;;
    mount)
        require_root
        mount_bundle
        ;;
    cleanup-env)
        require_root
        cleanup_environment
        ;;
    setup) setup ;;
    refresh) refresh ;;
    remove) remove ;;
    *)
        warn "usage: $0 {supported|status|repair-permissions|build|mount|cleanup-env|setup|refresh|remove}"
        exit 2
        ;;
esac

#!/bin/bash
# name: resolvehw
# version: 1.0
# description: resolvehw_desc
# icon: resolve.svg
# repo: https://github.com/EdvinNilsson/ffmpeg_encoder_plugin
# compat: ubuntu, debian, fedora, arch, cachy, rhel, suse
# cachyos-mirrors-required: 0

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/helpers.lib"
_lang_

BUNDLE_FILE="ffmpeg_encoder_plugin.dvcp.bundle.zip"
BUNDLE_URL="https://github.com/EdvinNilsson/ffmpeg_encoder_plugin/releases/latest/download/$BUNDLE_FILE"

# Download and extract the plugin bundle.
# download_file falls back to curl when wget fails or crashes; some distro wget
# builds (PikaOS/Debian sid 1.25.0) abort in their exit cleanup with glibc heap
# corruption ("double free or corruption (out)") after the archive is already
# fully written, which made the install fail even though the download succeeded.
# Remove any stale archive first and force the output name so a retry never
# unpacks an earlier partial file.
download_bundle () {
    rm -rf ffmpeg_encoder_plugin.dvcp.bundle "$BUNDLE_FILE"
    download_file "$BUNDLE_URL" "$BUNDLE_FILE" \
        || fatal "Failed to download plugin bundle."
    [ -s "$BUNDLE_FILE" ] || fatal "Failed to download plugin bundle."
    unzip -o "$BUNDLE_FILE" || fatal "Failed to extract plugin bundle."
    [ -d ffmpeg_encoder_plugin.dvcp.bundle ] || fatal "Plugin bundle was not found after extraction."
}

install_nobox () {
    resolve_local_installed || fatal "$noresolve"
    prep_tmp_noram
    download_bundle

    prep_dir /opt/resolve/IOPlugins/
    prep_dir_edit /opt/resolve/IOPlugins/ffmpeg_encoder_plugin.dvcp.bundle
    sudo_ rm -rf -- /opt/resolve/IOPlugins/ffmpeg_encoder_plugin.dvcp.bundle || fatal "Failed to replace plugin bundle."

    copy_ -r ffmpeg_encoder_plugin.dvcp.bundle /opt/resolve/IOPlugins/ || fatal "Failed to install plugin bundle."
    if is_fedora || is_rhel; then
        call_script codecfix
    elif is_suse; then
        pkg_brew ffmpeg-full
    elif is_ubuntu || is_debian; then
        pkg_install ffmpeg
    elif is_arch || is_cachy || is_manjaro; then
        pkg_install ffmpeg davinci-ffmpeg-encoder-plugin
    fi
    if is_icr_capable && ! is_hybridgpu; then
        call_script intelxe
    fi
}
install_dvbox() {
    resolve_dvbox_installed davincibox || fatal "DaVinci Resolve is not currently installed in DaVinciBox."
    prep_tmp_noram
    download_bundle
    distrobox_prep_dir davincibox /opt/resolve/IOPlugins/
    distrobox_prep_dir_edit davincibox /opt/resolve/IOPlugins/ffmpeg_encoder_plugin.dvcp.bundle
    distrobox enter davincibox -- rm -rf -- /opt/resolve/IOPlugins/ffmpeg_encoder_plugin.dvcp.bundle 2>/dev/null \
        || distrobox enter davincibox -- sudo rm -rf -- /opt/resolve/IOPlugins/ffmpeg_encoder_plugin.dvcp.bundle \
        || fatal "Failed to replace plugin bundle in DaVinciBox."
    distrobox_copy_ davincibox -r ffmpeg_encoder_plugin.dvcp.bundle /opt/resolve/IOPlugins/ \
        || fatal "Failed to install plugin bundle into DaVinciBox."
    distrobox enter davincibox -- sudo dnf install https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-$(distrobox enter davincibox -- rpm -E %fedora).noarch.rpm \
        https://mirrors.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-$(distrobox enter davincibox -- rpm -E %fedora).noarch.rpm || fatal "Failed to add RPMFusion repositories in DaVinciBox."
    distrobox enter davincibox -- sudo dnf swap ffmpeg-free ffmpeg --allowerasing -y || fatal "Failed to swap ffmpeg packages in DaVinciBox."
    if is_intel; then
        distrobox enter davincibox -- sudo dnf install intel-media-driver intel-vpl-gpu-rt -y || fatal "Failed to install Intel media drivers in DaVinciBox."
    fi
}

run_target() {
    case "$1" in
        "DaVinciBox") install_dvbox ;;
        "Local Installation") install_nobox ;;
        *) fatal "Invalid DaVinci Resolve installation target: $1" ;;
    esac
}

if [ "$AUTO_DVBOX" = "1" ]; then
    install_dvbox
elif [ "$AUTO_DVNAT" = "1" ]; then
    install_nobox
else
    TARGETS=()
    DVBOX_BROKEN=0

    if resolve_local_installed; then
        TARGETS+=("Local Installation")
    fi
    if resolve_dvbox_exists davincibox; then
        if resolve_dvbox_installed davincibox; then
            TARGETS+=("DaVinciBox")
        else
            DVBOX_BROKEN=1
        fi
    fi

    if [ ${#TARGETS[@]} -eq 0 ]; then
        if [ "$DVBOX_BROKEN" = "1" ]; then
            fatal "The davincibox container exists but DaVinci Resolve was not found in it, or the container could not be started. Start it with 'distrobox enter davincibox' and try again."
        fi
        fatal "$noresolve"
    elif [ ${#TARGETS[@]} -eq 1 ]; then
        run_target "${TARGETS[0]}"
    else
        while true; do
            CHOICE=$(radioselect --no-default --title "DaVinci Resolve FFMPEG Plugin" --text "$msg229" \
                "${TARGETS[@]}" \
                "Cancel") || exit 100

            case "$CHOICE" in
                "DaVinciBox"|"Local Installation")
                    run_target "$CHOICE"
                    break
                    ;;
                "Cancel") exit 100 ;;
                *) echo "Invalid Option" ;;
            esac
        done
    fi
fi

info "DaVinci Resolve FFmpeg Plugin installed successfully!"

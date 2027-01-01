#!/bin/bash
# name: DaVinci Resolve
# version: 1.0
# description: davinci_desc
# icon: resolve.svg
# hybridgpu: !ostree, !solus
# gpu: nvidia, rocm, rusticl, xe
# compat: !steamos

# functions
# Run a helper script from the autoresolvedeb repository and propagate its
# real exit status. The old `./script; rm script` pattern returned the status
# of `rm`, so a cancelled or failed installation still looked successful.
_davinci_run_downloaded () {
    local url="$1" file="$2" status
    download_file "$url" "$file" || fatal "Failed to download $file."
    chmod +x "$file" || fatal "Failed to prepare $file."
    "./$file"
    status=$?
    rm -f -- "$file"
    return "$status"
}

davincinatd () {
    { is_rhel && dv_rhel; } || true

    # opencl check for AMD/Intel GPUs
    if is_intel || is_amd; then
        if ! clinfo_chk; then
            fatal "$nocl"
        fi
    fi
    if is_debian || is_ubuntu; then
        _davinci_run_downloaded "https://raw.githubusercontent.com/psygreg/autoresolvedeb/main/linuxtoys/autoresolvedeb.sh" autoresolvedeb.sh || return $?
    elif is_arch || is_cachy; then
        _davinci_run_downloaded "https://raw.githubusercontent.com/psygreg/autoresolvedeb/main/linuxtoys/autoresolvepkg.sh" autoresolvepkg.sh || return $?
    elif is_fedora; then
        _davinci_run_downloaded "https://raw.githubusercontent.com/psygreg/autoresolvedeb/main/linuxtoys/autoresolverpm.sh" autoresolverpm.sh || return $?
    elif is_suse; then
        _davinci_run_downloaded "https://raw.githubusercontent.com/psygreg/autoresolvedeb/main/linuxtoys/autoresolverpm.sh" autoresolverpm.sh || return $?
    fi
    resolve_local_installed || fatal "DaVinci Resolve installation did not complete."
}

# Rusticl must be installed in the container, not only on its host.
dv_rusticl_container() {
    if is_rusticl_capable && ! is_rocm_capable; then
        RUSTICL_CONTAINER=davincibox call_script rusticl || fatal "Failed to install Rusticl in DaVinciBox"
        local desktop_file="$HOME/.local/share/applications/DaVinciResolve.desktop"
        if [[ -f "$desktop_file" ]]; then
            prep_edit "$desktop_file"
            sed -i 's|^Exec=.*|Exec=distrobox-enter -n davincibox -- env RUSTICL_ENABLE=radeonsi /opt/resolve/bin/resolve|' "$desktop_file" || return 1
        fi
    fi
}

davinciboxd () {
    _davinci_run_downloaded "https://raw.githubusercontent.com/psygreg/autoresolvedeb/main/linuxtoys/autodavincibox.sh" autodavincibox.sh
}

dv_rhel () {
    dv_rhel_in () {
        check_disk_space "$_upkgname"
        sudo_rq
        rpmfusion_chk # needs EPEL

        # dependencies -- compile python2
        sudo dnf groupinstall -y "Development Tools"
        pkg_install fuse gcc openssl-devel bzip2-devel libffi-devel wget tar curl
        prep_tmp_noram
        download_file "https://www.python.org/ftp/python/2.7.18/Python-2.7.18.tgz" Python-2.7.18.tgz || fatal "unable to get dependency python2"
        tar xzf Python-2.7.18.tgz && cd Python-2.7.18
        export CFLAGS="-std=c11"
        ./configure --with-system-ffi --with-computed-gotos --enable-optimizations --enable-unicode=ucs4
        make -j$(nproc) build_all
        sudo make altinstall
        sudo ln -s /usr/local/bin/python2.7 /usr/local/bin/python2
        { which python2 &>/dev/null && echo "Python2 installation successful. Proceeding to Resolve installation."; } || fatal "Dependency python2 installation failed."

        # resolve dependencies
        pkg_install qt5-qtbase-gui libxcb glib2 apr-util mesa-libGLU libxcrypt-compat zlib-ng zlib-ng-compat
        if is_rusticl_capable && ! is_rocm_capable; then
            call_script rusticl || fatal "Failed to install Rusticl"
        fi
        { is_rocm_capable && pkg_install rocm-comgr rocm-runtime rccl rocalution rocblas rocfft rocm-smi rocsolver rocsparse rocm-device-libs rocminfo rocm-hip hiprand rocm-opencl clinfo && sudo usermod -aG render,video "$USER"; } || true
        { is_icr_capable && pkg_install intel-compute-runtime; } || true
        {( is_nvidia && ( rpm -qi "cuda" &>/dev/null || rpm -qi "cuda-drivers" &>/dev/null )) || fatal "Missing cuda drivers. Please install them from the Drivers menu according to your GPU."; } || true

        # install resolve
        getresolve
        rm -f -- "${_archive_run_name}.run"
        unzip -o "$_archive_name.zip" || fatal "Failed to extract the DaVinci Resolve archive."
        prep_dir /opt/resolve
        chmod +x "${_archive_run_name}.run" || fatal "Failed to prepare the DaVinci Resolve installer."
        export SKIP_PACKAGE_CHECK=1
        ./${_archive_run_name}.run || fatal "Failed to install Resolve"
        resolve_local_installed || fatal "DaVinci Resolve installation did not complete."
        # libs patch
        sudo_rq
        sudo mkdir -p /opt/resolve/libs/disabled
        move_ /opt/resolve/libs/libglib* /opt/resolve/libs/disabled/
        move_ /opt/resolve/libs/libgio* /opt/resolve/libs/disabled/
        move_ /opt/resolve/libs/libgmodule* /opt/resolve/libs/disabled/

        if [ "$_upkgname" = "davinci-resolve-studio" ]; then
            export AUTO_DVNAT=1
            # call_script resolveaac
            call_script resolvehw
        fi

        info "$finishmsg"
    }

    while true; do
		CHOICE=$(radioselect --no-default --title "DaVinci Resolve installer for RHEL" --text "Which version do you want to install?" "Free" "Studio" "$msg070") || break

		case $CHOICE in
			"Free") _upkgname='davinci-resolve'
    			dv_rhel_in
				break ;;
			"Studio") _upkgname='davinci-resolve-studio'
	  			dv_rhel_in
    			break ;;
			"$msg070") exit 100;;
			*) echo "Invalid Option" ;;
		esac
	done
}

davinciboxatom () {

    dv_atom_deps () {
        # Ensure the distrobox runtime before setup.sh runs: its toolbox
        # fallback creates a container the plugin/ROCm/Rusticl paths cannot
        # enter.
        pkg_install --ostreecheck toolbox podman lshw distrobox
        if is_nvidia; then
            pkg_install curl
            curl -fsSL https://nvidia.github.io/libnvidia-container/stable/rpm/nvidia-container-toolkit.repo | \
                sudo tee /etc/yum.repos.d/nvidia-container-toolkit.repo >/dev/null || fatal "Failed to add the NVIDIA container toolkit repository."
            pkg_install --ostreecheck nvidia-container-toolkit nvidia-container-toolkit-base libnvidia-container-tools libnvidia-container1
            summon_optimizers
            nvidia_ctkpatch
        fi
    }

    # installation
    dv_atom_in () {
        # Download into the disk-backed cache, not /tmp: Fedora mounts /tmp as
        # a tmpfs sized to half of RAM, and the ~4 GiB Resolve archive plus
        # its extraction does not fit there on low-memory machines (an 8 GiB
        # host gets a ~3.8 GiB /tmp, so curl fails partway through the file).
        # This also makes the destination the filesystem check_disk_space checks.
        prep_tmp_noram
        local clone_dir
        clone_dir="$(pwd)/davincibox"
        rm -rf -- "$clone_dir"
        check_disk_space "$_upkgname"
        sudo_rq
        dv_atom_deps
        git clone https://github.com/zelikos/davincibox.git || fatal "Failed to download DaVinciBox."
        sleep 1
        cd davincibox || fatal "Failed to enter DaVinciBox directory."
        getresolve
        rm -f -- "${_archive_run_name}.run"
        unzip -o "$_archive_name.zip" || fatal "Failed to extract the DaVinci Resolve archive."
        chmod +x "${_archive_run_name}.run" || fatal "Failed to prepare the DaVinci Resolve installer."
        chmod +x setup.sh
        if is_nvidia; then
            # Upstream fixes for the NVIDIA container path: use --gpus all
            # instead of the broken CDI device request, and work around the
            # podman 6.2.0 idmapped-mount regression with a scoped crun wrapper.
            sed -i 's|--additional-flags "--device nvidia.com/gpu=all"|--additional-flags "--gpus all"|' setup.sh \
                || fatal "Failed to patch the NVIDIA container flags into setup.sh."
            dvbox_prepare_crun_wrapper
            [[ -n "$_dvbox_wrapper" ]] || fatal "Failed to prepare the crun runtime wrapper."
            sed -i "s|--additional-flags \"|--additional-flags \"--runtime $_dvbox_wrapper |" setup.sh \
                || fatal "Failed to patch the crun wrapper into setup.sh."
        fi
        if ./setup.sh "./$_archive_run_name.run"; then
            distrobox_created davincibox
        else
            fatal "Failed to create DaVinciBox container."
        fi
        resolve_dvbox_installed davincibox \
            || fatal "DaVinci Resolve installation did not complete in DaVinciBox."
        # set up ROCm inside davincibox for a sizable performance increase for AMD GPUs
        if is_rocm_capable; then
            distrobox enter davincibox -- bash -c "sudo dnf install -y rocm-comgr rocm-runtime rccl rocalution rocblas rocfft rocm-smi rocsolver rocsparse rocm-device-libs rocminfo rocm-hip hiprand rocm-opencl clinfo && sudo usermod -aG render,video \$USER" \
                || fatal "Failed to install ROCm in DaVinciBox."
            # stop to ensure usermod takes effect before usage of the software
            distrobox stop davincibox
        fi
        dv_rusticl_container
        # Remove the actual clone. The old 'cd $HOME; rm -rf davincibox' never
        # touched the cached clone and could delete an unrelated ~/davincibox.
        cd "$HOME"
        rm -rf -- "$clone_dir" # cleanup

        if [ "$_upkgname" = "davinci-resolve-studio" ]; then
            export AUTO_DVBOX=1
            # call_script resolveaac
            call_script resolvehw
        fi

        zeninf "$finishmsg"
    }

	while true; do
		CHOICE=$(radioselect --no-default --title "AutoDaVinciBox" --text "Which version do you want to install?" "Free" "Studio" "$msg070") || break

		case $CHOICE in
			"Free") _upkgname='davinci-resolve'
    			dv_atom_in
				break ;;
			"Studio") _upkgname='davinci-resolve-studio'
	  			dv_atom_in
    			break ;;
			"$msg070") exit 100;;
			*) echo "Invalid Option" ;;
		esac
	done
}
# if on atomic distros, go straight to davincibox
source "$SCRIPT_DIR/libs/helpers.lib"
_lang_
# warn about just installing Resolve, and still requiring a purchase from BMD to use Studio
zenwrn "$msg034"
prep_tmp
export SCRIPT_DIR
if is_ostree; then
    { ! is_hybridgpu && davinciboxatom; } || die "$incompatmsg"
elif is_solus; then
    { ! is_hybridgpu && davinciboxd; } || die "$incompatmsg"
elif is_hybridgpu || is_zorin; then
    davincinatd
else
    # menu
    while true; do

        CHOICE=$(radioselect --no-default --title "DaVinci Resolve" "$msg231" "$msg232" "$msg070") || break

        case $CHOICE in
        "$msg231") davinciboxd && break ;;
        "$msg232") davincinatd && break ;;
        "$msg070") exit 100;;
        *) echo "Invalid Option" ;;
        esac

    done
fi

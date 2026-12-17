#!/bin/bash
# name: Waydroid
# version: 1.0
# description: waydroid_desc
# icon: waydroid.svg
# compat: fedora, solus, ostree, debian, ubuntu, arch, cachy, ublue, rhel
# nocontainer
# gpu: Amd, Intel
# repo: https://waydro.id/
# systemd: yes
# wayland: yes
# cachyos-mirrors-required: 0

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/helpers.lib"

# Some Wayland sessions leave XDG_SESSION_TYPE unset; WAYLAND_DISPLAY is the
# same fallback the app uses when it advertises Wayland-only entries.
if [ "${XDG_SESSION_TYPE:-}" = "wayland" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
    askpass
    if is_debian || is_ubuntu; then
        sudo apt install -y ca-certificates # not declaring because removal may break OS
        if [[ "$UBUNTU_CODENAME" =~ ^(noble|resolute)$ ]] || [[ "$VERSION_CODENAME" =~ ^(bookworm|bullseye)$ ]]; then
            curl -s https://repo.waydro.id | sudo bash
        elif [ "$VERSION_CODENAME" = "trixie" ]; then
            enable_debian_backports
        fi
        sleep 1
        pkg_install python3-venv
    fi
    pkg_install --ostreecheck waydroid python3
    if ! command -v iptables &> /dev/null; then
        # Do not record iptables for removal; other services may rely on it.
        pkg_install --ostreecheck --ignore-appends iptables
    fi
    sudo waydroid init -c https://ota.waydro.id/system -v https://ota.waydro.id/vendor -s GAPPS
    sysd_enable waydroid-container
    if command -v firewall-cmd &> /dev/null; then # fedora rules for waydroid networking
        sudo firewall-cmd --zone=trusted --add-interface=waydroid0 --permanent
    elif command -v ufw &> /dev/null; then # other systems with ufw
        sudo ufw allow 53
        sudo ufw allow 67
        sudo ufw default allow FORWARD
    fi
    if command -v iptables &> /dev/null; then
        sudo iptables -P FORWARD ACCEPT # forward policy accept for iptables
    else
        warn "iptables is not available; Waydroid networking may not work properly."
    fi
    if question "Waydroid" "$msg283" 300 300; then
        waydroid session stop
        sudo waydroid container stop
        prep_tmp_noram
        checkout_dir="waydroid_script_$$"
        git clone --depth=1 https://github.com/casualsnek/waydroid_script "$checkout_dir" || fatal "waydroid_script repository fetching unsuccesful"
        cd "$checkout_dir" || fatal "waydroid_script repository not found at expected location"
        call_script pip
        python3 -m venv venv
        venv/bin/pip install -r requirements.txt
        # Patch SyntaxWarning: invalid escape sequences in regex patterns
        # See: psygreg/linuxtoys issue #494
        sed -i 's#re\.findall("(\[a-zA-Z0-9\]+)\\.zip"#re.findall(r"([a-zA-Z0-9]+)\\.zip"#g' stuff/houdini.py stuff/ndk.py stuff/widevine.py
        sed -i "s|re\.search('lib(.*)\\\\.so'|re.search(r'lib(.*)\\\\.so'|" stuff/magisk.py
        sed -i 's#ignore="\^\(e2fsck\|resize2fs\)#ignore=r"^\1#g' tools/images.py
        # Detect CPU vendor for proper ARM translation layer
        CPU_VENDOR=$(grep -m1 'vendor_id' /proc/cpuinfo | awk '{print $3}')
        if [[ "$CPU_VENDOR" == "GenuineIntel" ]]; then
            sudo venv/bin/python3 main.py install libhoudini
        elif [[ "$CPU_VENDOR" == "AuthenticAMD" ]]; then
            sudo venv/bin/python3 main.py install libndk
        fi
    fi
    zeninf "$msg284"
    xdg-open https://docs.waydro.id/faq/google-play-certification
else
    fatal "$msg219"
fi

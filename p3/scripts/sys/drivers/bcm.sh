#!/bin/bash
# name: Broadcom WiFi
# version: 1.0
# description: bcm_desc
# icon: bcm.png
# compat: fedora, ostree, ublue, arch, cachy, rhel
# reboot: yes
# nocontainer

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/helpers.lib"
_lang_
sudo_rq
if is_fedora || is_ostree || is_rhel; then
    rpmfusion_chk akmod-wl
    if sudo mokutil --sb-state | grep -q "SecureBoot enabled"; then
        call_script modsign
    fi
    pkg_install akmod-wl
elif is_arch || is_cachy; then
    pkg_install linux-headers broadcom-wl-dkms
fi
zeninf "$msg036"
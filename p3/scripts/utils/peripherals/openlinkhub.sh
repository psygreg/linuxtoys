#!/bin/bash
# name: OpenLinkHub
# version: 1.0
# description: openlinkhub_desc
# icon: corsair.svg
# repo: https://github.com/jurkovic-nikola/OpenLinkHub
# compat: ubuntu, debian, fedora, ostree, ublue, arch, cachy, rhel, suse, steamos

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_

OLH_API_URL="https://api.github.com/repos/jurkovic-nikola/OpenLinkHub/releases/latest"
OLH_INSTALLER_URL="https://raw.githubusercontent.com/jurkovic-nikola/OpenLinkHub/main/remote-install.sh"
OLH_ARCHIVE="OpenLinkHub.tar.gz"
OLH_INSTALLER="openlinkhub-remote-install.sh"

askpass
prep_tmp_noram
if is_ostree || is_steamos; then
    # Resolve the real asset URL from the release metadata instead of
    # rebuilding the filename from the tag; future asset renames keep working.
    olh_asset_url=$(curl -fsSL --retry 3 --connect-timeout 15 "$OLH_API_URL" |
        jq -r '.assets[] | select(.name | test("(amd64|x86_64).*\\.tar\\.gz$"))
            | .browser_download_url' | head -n 1)
    [ -n "$olh_asset_url" ] || fatal "Could not find the latest OpenLinkHub release archive."
    curl -fsSL --retry 3 --connect-timeout 15 -o "$OLH_ARCHIVE" "$olh_asset_url" \
        || fatal "Failed to download the OpenLinkHub release archive."
    tar -xzf "$OLH_ARCHIVE" -C "$HOME/" \
        || fatal "Failed to extract the OpenLinkHub release archive."
    rm -f "$OLH_ARCHIVE"
    cd "$HOME/OpenLinkHub" || fatal "OpenLinkHub install directory was not extracted."
    chmod +x install-user-space.sh
    # install-user-space.sh currently runs `chmod -x /etc/udev/rules.d`
    # instead of chmodding the rule file, which strips the directory's execute
    # bits. Restore the original mode even if the installer aborts midway.
    olh_udev_mode=$(stat -c '%a' /etc/udev/rules.d 2>/dev/null || true)
    if [ -n "$olh_udev_mode" ] && (( (8#$olh_udev_mode & 0111) == 0 )); then
        # An older run already stripped the execute bits; restore the default.
        olh_udev_mode=755
    fi
    olh_restore_udev_mode() {
        [ -n "$olh_udev_mode" ] || return 0
        [ "$(stat -c '%a' /etc/udev/rules.d 2>/dev/null || true)" != "$olh_udev_mode" ] || return 0
        sudo_ chmod "$olh_udev_mode" /etc/udev/rules.d 2>/dev/null ||
            warn "Could not restore permissions on /etc/udev/rules.d. Run: sudo chmod $olh_udev_mode /etc/udev/rules.d"
    }
    trap olh_restore_udev_mode EXIT
    ./install-user-space.sh || fatal "OpenLinkHub installation failed."
    olh_restore_udev_mode
    trap - EXIT
else
    # Download first so a failed transfer is reported instead of being masked
    # by an empty `curl | bash` pipeline.
    curl -fsSL --retry 3 --connect-timeout 15 -o "$OLH_INSTALLER" "$OLH_INSTALLER_URL" \
        || fatal "Failed to download the OpenLinkHub installer."
    bash "$OLH_INSTALLER" || fatal "OpenLinkHub installation failed."
    rm -f "$OLH_INSTALLER"
fi
_append_transmap "created $HOME/.config/systemd/user/OpenLinkHub.service"
_append_transmap "created $HOME/OpenLinkHub"
_append_transmap "created /etc/udev/rules.d/99-openlinkhub.rules"
_append_transmap "sysd usermode enabled OpenLinkHub.service"
if systemctl --user start OpenLinkHub.service; then
    _append_transmap "sysd usermode started OpenLinkHub.service"
else
    warn "OpenLinkHub was installed, but its user service could not be started. It will start at your next login."
fi
# Detach the browser so its GPU/zygote diagnostics do not pollute this run's
# log; they are not OpenLinkHub errors.
_lt_host_exec xdg-open "http://127.0.0.1:27003" >/dev/null 2>&1 &
info "$rebootmsg"

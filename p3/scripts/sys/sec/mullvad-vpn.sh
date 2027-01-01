#!/bin/bash
# name: Mullvad VPN
# version: 1.0
# description: Mullvad VPN
# icon: mullvadvpn.svg
# compat: ubuntu, debian, fedora, arch, cachy, ostree, ublue, rhel
# repo: https://mullvad.net/vpn
# cachyos-mirrors-required: 0

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_
sudo_rq
if is_debian || is_ubuntu; then
	prep_tmp
	download_file https://repository.mullvad.net/deb/mullvad-keyring.asc mullvad-keyring.asc \
		|| fatal "Failed to download the Mullvad keyring."
	sudo install -Dm644 mullvad-keyring.asc /usr/share/keyrings/mullvad-keyring.asc
	echo "deb [signed-by=/usr/share/keyrings/mullvad-keyring.asc arch=$( dpkg --print-architecture )] https://repository.mullvad.net/deb/stable stable main" | sudo tee /etc/apt/sources.list.d/mullvad.list
	sudo apt-get update
elif is_fedora || is_ostree || is_rhel; then
	if is_ostree; then
		prep_tmp
		download_file https://repository.mullvad.net/rpm/stable/mullvad.repo || fatal "Failed to download Mullvad repository file."
		sudo install -o root -g root -m 644 mullvad.repo /etc/yum.repos.d/
		rpm-ostree refresh-md
	else
		sudo dnf config-manager addrepo --from-repofile=https://repository.mullvad.net/rpm/stable/mullvad.repo
	fi
fi
pkg_install mullvad-vpn
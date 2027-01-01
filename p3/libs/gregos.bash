#!/bin/bash
# name: GregOS setup
# gregos-version: 3
# version: 1.0
# description: gregos_desc
# icon: linuxtoys.svg
# compat: gregos
# revert: no
# registry: no

# Drop Bazzite's preinstalled Flatpaks that gregOS does not use.
flatpak remove -y io.github.flattool.Warehouse org.kde.okular org.kde.gwenview org.kde.kcalc org.kde.haruna com.vysp3r.ProtonPlus com.github.Matoking.protontricks io.github.DenysMb.Kontainer

# fix flatpak theming
call_script flattheme

# fix GTK4 app rendering for Intel Arc and Nvidia
call_script gtk-bmg-fix

# Install Hermes Agent from its official AppImage unless already present.
# pkg_fromurl resolves the versioned asset name from the download redirect
# and routes .AppImage files through pkg_appimage.
if ! command -v hermes >/dev/null 2>&1 &&
    ! compgen -G "$HOME/AppImages/HermesBundled-*.AppImage" >/dev/null 2>&1; then
    LINUXTOYS_APP_ID=hermes-agent pkg_fromurl https://hermesagent.com/download/linux \
        || die "Failed to install Hermes Agent"
fi

call_script nerdfonts --font JetBrainsMono

# Install NiriMod through the Nix subsystem so it is registered as a normal
# removable Nix application.
call_script nirimod || die "Failed to install NiriMod from Nix"

# Prepare a dotfile for editing: back up if it exists, record creation otherwise.
_prep_edit_or_create() {
    if [ -f "$1" ]; then
        prep_edit "$1"
    else
        prep_create "$1"
    fi
}

_prep_edit_or_create "$HOME/.sloth-bash"
_prep_edit_or_create "$HOME/.alias-list"
_prep_edit_or_create "$HOME/.config/starship.toml"

pkg_brew starship
download_file https://raw.githubusercontent.com/psygreg/sloth-bash/main/sloth-bash "$HOME/.sloth-bash" || fatal "Failed to download sloth-bash files."
download_file https://raw.githubusercontent.com/psygreg/sloth-bash/main/alias-list "$HOME/.alias-list" || fatal "Failed to download sloth-bash files."
download_file https://raw.githubusercontent.com/psygreg/sloth-bash/main/starship.toml "$HOME/.config/starship.toml" || fatal "Failed to download sloth-bash files."

if [[ -f ~/.bashrc ]]; then
    if ! grep -q "source ~/.sloth-bash" ~/.bashrc; then
        echo "source ~/.sloth-bash" >> ~/.bashrc
    fi
else
    if ! grep -q "source ~/.sloth-bash" ~/.profile; then
        echo "source ~/.sloth-bash" >> ~/.profile
    fi
fi

call_script swapfile

call_script LATENCYDEVIL

pkg_flat net.nokyan.Resources

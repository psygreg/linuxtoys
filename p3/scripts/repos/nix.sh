#!/bin/bash
# name: Nix Packages
# version: 1.4
# description: nixpkgs_desc
# icon: nix.svg
# compat: arch, cachy, fedora, debian, ubuntu, suse, solus
# repo: https://github.com/NixOS/nixpkgs
# revert: arch, cachy, fedora
# systemd: yes
# architectures: x86_64, aarch64
# requires-script-api: 1

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_

sudo_rq
if is_arch || is_cachy; then
	pkg_install nix || die "Failed to install Nix"
	# The Arch package ships nix-daemon but leaves it disabled. Without the
	# daemon, an unprivileged Nix client selects the local store and fails
	# with: error: creating directory "/nix/store": Permission denied.
	sysd_enable nix-daemon.service
	sysd_start nix-daemon.service
	[ -f ~/.bashrc ] && { prep_edit ~/.bashrc && \
		echo -e 'export PATH="$HOME/.nix-profile/bin:$PATH"' >> ~/.bashrc;
	}
	[ -f ~/.profile ] && { prep_edit ~/.profile && \
		echo -e 'export XDG_DATA_DIRS="$HOME/.nix-profile/share:$XDG_DATA_DIRS"' >> ~/.profile;
	}
	[ -f ~/.bash_profile ] && { prep_edit ~/.bash_profile && \
		echo -e 'export XDG_DATA_DIRS="$HOME/.nix-profile/share:$XDG_DATA_DIRS"' >> ~/.bash_profile;
	}
elif is_fedora; then
	# Fedora 43+ ships Nix as official packages. Use the multiuser daemon
	# setup recommended upstream; the packages provide the shell profile
	# integration under /etc/profile.d for new login shells.
	pkg_install nix nix-daemon || die "Failed to install Nix"
	sysd_enable nix-daemon.service
	sysd_start nix-daemon.service
else
	# Elsewhere use the official installer in multi-user (daemon) mode, the
	# setup upstream recommends. It needs root, creates the build users,
	# enables nix-daemon and installs its shell profile integration
	# system-wide for new login shells. The AppImage has no declared native
	# dependencies, so make sure its downloader and archive tools exist here
	# instead of assuming the host image ships them. The check must be for
	# the system copy, not the AppImage's bundled PATH: the installer runs
	# through sudo, whose reset PATH only reaches host locations.
	nix_installer_tool_visible() {
		local tool="$1" directory
		for directory in \
			/usr/local/sbin /usr/local/bin /usr/sbin /usr/bin /sbin /bin; do
			[ -x "$directory/$tool" ] && return 0
		done
		return 1
	}
	installer_packages=()
	for installer_tool in curl tar xz; do
		nix_installer_tool_visible "$installer_tool" && continue
		case "$installer_tool" in
			xz)
				if is_debian || is_ubuntu; then
					installer_packages+=(xz-utils)
				else
					installer_packages+=(xz)
				fi
				;;
			*) installer_packages+=("$installer_tool") ;;
		esac
	done
	if [ ! -e /etc/ssl/certs/ca-certificates.crt ] \
		&& [ ! -e /etc/pki/tls/certs/ca-bundle.crt ]; then
		installer_packages+=(ca-certificates)
	fi
	((${#installer_packages[@]})) && {
		pkg_install "${installer_packages[@]}" ||
			die "Failed to install the Nix installer dependencies"
	}
	for installer_tool in curl tar xz; do
		nix_installer_tool_visible "$installer_tool" ||
			die "The Nix installer requires $installer_tool, but it is unavailable"
	done
	nix_installer=$(mktemp) || die "Failed to create a temporary file for the Nix installer"
	trap 'rm -f -- "$nix_installer"' EXIT
	curl --proto '=https' --tlsv1.2 -fsSL -o "$nix_installer" \
		https://nixos.org/nix/install ||
		die "Failed to download the Nix installer"
	sudo_ sh "$nix_installer" --daemon --yes ||
		die "Failed to install Nix"
fi

# Nix packages' bubblewrap wrappers bind /etc/zoneinfo. Some distributions
# keep tzdata only under /usr/share/zoneinfo, so link it for Nix applications.
# NixOS and gregOS provide the path themselves and are skipped by the helper.
nix_available && {
	_nix_ensure_zoneinfo || zenwrn "Could not create the /etc/zoneinfo compatibility link."
}

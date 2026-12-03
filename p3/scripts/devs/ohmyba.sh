#!/bin/bash
# name: Oh My Bash
# version: 1.0
# description: omb_desc
# icon: ohmybash.png
# repo: https://ohmybash.nntoan.com
# revert: internal
# compat: !cachy, !steamos

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_
prep_edit "$HOME/.bashrc"
_OSH=${OSH:-~/.oh-my-bash}
[ -d ${_OSH} ] && {
	question "Oh My Bash" \
	"You already have Oh My Bash installed.\n\nWould you like to uninstall?" \
	360 300 && {
		yes | "${_OSH}"/tools/uninstall.sh && { zeninf "$msg018"; }
	}
	exit 0;
}

bash -c "$(curl -fsSL https://raw.githubusercontent.com/ohmybash/oh-my-bash/master/tools/install.sh)" --unattended && {	zeninf "$msg018"; } || { fatal "Installation failure"; }

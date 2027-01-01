#!/bin/bash
# name: POR.ai
# version: 1.0
# description: porai_desc
# icon: por-ai.svg
# repo: https://github.com/narayanls/por-ai
# compat: !steamos

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_

sudo_rq
# Resolve latest .flatpak bundle and version tag from GitHub releases
GITHUB_API="https://api.github.com/repos/narayanls/por-ai/releases/latest"
GITHUB_JSON=$(curl -fsSL "$GITHUB_API")
LATEST_BUNDLE_URL=$(echo "$GITHUB_JSON" | grep 'browser_download_url' | grep '\.flatpak"' | head -1 | cut -d'"' -f4)
LATEST_VERSION=$(echo "$GITHUB_JSON" | grep '"tag_name"' | head -1 | cut -d'"' -f4 | sed 's/^v//')
if [ -z "$LATEST_BUNDLE_URL" ]; then
    fatal "Could not find a .flatpak asset in the latest POR.ai release."
fi

prep_tmp
download_file "$LATEST_BUNDLE_URL" "por-ai-$LATEST_VERSION.flatpak" || fatal "Failed to download POR.ai flatpak bundle."

# Ensure required GNOME runtime is available before installing the bundle
pkg_flat org.gnome.Platform//50

# Install bundle for current user
pkg_fromfile "por-ai-$LATEST_VERSION.flatpak"

zeninf "$finishmsg"

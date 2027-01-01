#!/bin/bash
# name: Godot Engine 4
# version: 1.0
# description: godot_desc
# icon: godot.svg
# repo: https://godotengine.org

# --- Start of the script code ---
source "$SCRIPT_DIR/libs/linuxtoys.lib"
_lang_
prep_tmp
get_latest_godot_url() {
    local release_json status
    release_json="$(mktemp)" || return 1
    python3 "$SCRIPT_DIR/app/release_lookup.py" --json https://github.com/godotengine/godot > "$release_json" || {
        rm -f "$release_json"
        return 1
    }
    python3 "$SCRIPT_DIR/app/architecture_cli.py" release --kind zip --pattern '*stable_linux.x86_64.zip' "$release_json"
    status=$?
    rm -f "$release_json"
    return "$status"
}
GODOT_URL=$(get_latest_godot_url) || die "Could not find the latest Godot Engine Linux x86_64 release."
[ -n "$GODOT_URL" ] || die "Could not find the latest Godot Engine Linux x86_64 release."
GODOT_ZIP="Godot_latest_linux.x86_64.zip"
# first install
if [ ! -d "$HOME/.local/godot" ]; then
    download_file "$GODOT_URL" "$GODOT_ZIP" || die "Failed to download Godot Engine."
    _architecture_check files "$GODOT_ZIP"
    prep_dir "$HOME/.local/godot"
    unzip "$GODOT_ZIP"
    GODOT_BIN=$(ls Godot*_linux.x86_64)
    move_ "$GODOT_BIN" Godot
    mkdir -p "$HOME/.local/godot"
    copy_ Godot -f "$HOME/.local/godot"
    download_file https://raw.githubusercontent.com/psygreg/linuxtoys/refs/heads/master/resources/godot/godot.png || die "Failed to download Godot Engine desktop files."
    copy_ godot.png -f "$HOME/.local/godot"
    download_file https://raw.githubusercontent.com/psygreg/linuxtoys/refs/heads/master/resources/godot/godot.desktop || die "Failed to download Godot Engine desktop files."
    copy_ godot.desktop -f "$HOME/.local/share/applications/"
    sed -i "s|\$HOME|$HOME|g" "$HOME/.local/share/applications/godot.desktop"
else # update
    download_file "$GODOT_URL" "$GODOT_ZIP" || die "Failed to download Godot Engine."
    _architecture_check files "$GODOT_ZIP"
    unzip "$GODOT_ZIP"
    GODOT_BIN=$(ls Godot*_linux.x86_64)
    prep_edit "$HOME/.local/godot/Godot"
    move_ "$GODOT_BIN" Godot
    copy_ Godot -f "$HOME/.local/godot"
fi
zeninf "$msg018"

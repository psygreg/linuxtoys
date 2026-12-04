#!/usr/bin/env bash
# architectures: x86_64, aarch64
# requires-script-api: 1

# Docker discovers CLI plugins from ~/.docker/cli-plugins. Link Homebrew's
# docker-compose there and register the directory in the user's Docker config.
brew_bin=$(_brew_executable) || die "Homebrew is not installed"
compose_prefix=$(HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" --prefix docker-compose) \
    || die "Unable to determine docker-compose prefix"
compose_prefix="${compose_prefix%/}"
compose_bin="$compose_prefix/bin/docker-compose"
[[ -x "$compose_bin" ]] || die "Homebrew docker-compose binary not found: $compose_bin"

plugins_dir="$HOME/.docker/cli-plugins"
config="$HOME/.docker/config.json"
plugin_link="$plugins_dir/docker-compose"

prep_dir "$plugins_dir"
link_target=$(readlink -f -- "$plugin_link" 2>/dev/null) || link_target=""
binary_target=$(readlink -f -- "$compose_bin") || binary_target="$compose_bin"
if [[ "$link_target" != "$binary_target" ]]; then
    ln -sfn "$compose_bin" "$plugin_link" \
        || die "Failed to link Homebrew docker-compose into $plugins_dir"
    _append_transmap "created $plugin_link"
fi

tmp=$(mktemp "$config.XXXXXX") || die "Failed to prepare Docker config update"
trap 'rm -f "$tmp"' EXIT
filter='((."cliPluginsExtraDirs" // []) | if type == "array" then . else [] end) as $dirs | if ($dirs | index($dir)) != null then . else ."cliPluginsExtraDirs" = ($dirs + [$dir]) end'
if [[ -f "$config" ]]; then
    jq --arg dir "$plugins_dir" "$filter" "$config" > "$tmp" \
        || die "Failed to update $config"
    prep_edit "$config"
    chmod --reference="$config" "$tmp" 2>/dev/null || true
else
    jq -n --arg dir "$plugins_dir" "$filter" > "$tmp" \
        || die "Failed to create $config"
    prep_create "$config"
fi
mv -f "$tmp" "$config" || die "Failed to install $config"
trap - EXIT

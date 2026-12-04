#!/usr/bin/env bash
# architectures: x86_64, aarch64
# requires-script-api: 1

# Homebrew installs the rootless engine beside the Docker CLI in the shared
# prefix bin. Make that directory available for the setup tool's PATH checks,
# then configure the rootless daemon and its "rootless" CLI context.
brew_bin=$(_brew_executable) || die "Homebrew is not installed"
brew_prefix=$(HOMEBREW_NO_AUTO_UPDATE=1 "$brew_bin" --prefix) \
    || die "Unable to determine Homebrew prefix"
brew_prefix="${brew_prefix%/}"
case ":$PATH:" in
    *":$brew_prefix/bin:"*) ;;
    *) PATH="$brew_prefix/bin:$PATH" ;;
esac
export PATH
dockerd-rootless-setuptool.sh install \
    || die "Failed to set up rootless Docker Engine"

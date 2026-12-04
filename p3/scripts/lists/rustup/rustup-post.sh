#!/usr/bin/env bash
# architectures: x86_64, aarch64
# requires-script-api: 1

# Homebrew's rustup formula is keg-only: its cargo/rustc/rustdoc wrappers live
# in $(brew --prefix rustup)/bin, not in the Homebrew prefix's shared bin.
_brew_ensure_formula_path rustup \
    || die "Failed to expose Homebrew rustup binaries on PATH"

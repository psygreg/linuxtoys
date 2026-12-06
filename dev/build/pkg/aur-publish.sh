#!/usr/bin/env bash
# Publish the linuxtoys-bin AUR package for a LinuxToys release.
#
# Usage:
#   bash aur-publish.sh <version> <release-tarball> [--dry-run]
#
# The linuxtoys-bin PKGBUILD is derived from the canonical Arch package
# (dev/build/pkg/PKGBUILD) on every run, so dependencies, the arch array and
# the build/package functions cannot drift between the repository and the
# AUR. Only the identity-defining fields are rewritten: pkgname
# (linuxtoys-bin), conflicts (linuxtoys), pkgver and sha256sums. .SRCINFO is
# regenerated with makepkg, as the AUR requires.
#
# Environment:
#   AUR_GIT_URL             AUR repository clone/push URL. Defaults to
#                           ssh://aur@aur.archlinux.org/linuxtoys-bin.git.
#                           A local path or any other Git URL is accepted for
#                           testing; when it is set, AUR_KEY_FILE is optional.
#   AUR_KEY_FILE            File holding the AUR private SSH key (raw
#                           PEM/OpenSSH block, or its base64 form). When set,
#                           AUR_KNOWN_HOSTS_FILE is required and the key is
#                           only offered to aur.archlinux.org.
#   AUR_KNOWN_HOSTS_FILE    File holding the known_hosts entry for
#                           aur.archlinux.org.
#   AUR_DRY_RUN             Set to 1/true to stop after showing the diff.
#   AUR_COMMIT_NAME         Optional commit identity override; falls back to
#   AUR_COMMIT_EMAIL        the host's Git configuration.
#
# Requires: git, makepkg (Arch Linux), sha256sum and, for the AUR push,
# OpenSSH (ssh and ssh-keygen).

set -euo pipefail

ROOT_DIR="$PWD"
while [[ "${ROOT_DIR##*/}" != "linuxtoys" && "$ROOT_DIR" != "/" ]]; do
    ROOT_DIR="${ROOT_DIR%/*}"
done
if [ ! -r "$ROOT_DIR/dev/libs/utils.lib" ]; then
    echo "ERROR: run this script from inside the LinuxToys repository." >&2
    exit 1
fi
source "$ROOT_DIR/dev/libs/utils.lib"

usage() {
    echo "Usage: $0 <version> <release-tarball> [--dry-run]" >&2
    echo "Example: $0 7.2026.1205.0 .out/pkg/linuxtoys-7.2026.1205.0.tar.xz" >&2
}

if [ "$#" -lt 2 ]; then
    usage
    exit 1
fi

LT_VERSION="$1"
TARBALL="$2"
DRY_RUN="${AUR_DRY_RUN:-0}"
shift 2

for arg in "$@"; do
    case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h | --help)
        usage
        exit 0
        ;;
    *)
        _msg error "Unknown argument: $arg"
        usage
        exit 1
        ;;
    esac
done

if ! [[ "$LT_VERSION" =~ ^[0-9]+(\.[0-9]+)*$ ]]; then
    _msg error "Invalid version '$LT_VERSION': use plain dotted numbers (e.g. 7.2026.1205.0)."
    exit 1
fi

if [ ! -f "$TARBALL" ]; then
    _msg error "Release tarball not found: $TARBALL"
    exit 1
fi
if [ "$(basename -- "$TARBALL")" != "linuxtoys-$LT_VERSION.tar.xz" ]; then
    _msg error "Expected a tarball named linuxtoys-$LT_VERSION.tar.xz, got $(basename -- "$TARBALL")."
    exit 1
fi

for tool in git makepkg sha256sum; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        if [ "$tool" = "makepkg" ]; then
            _msg error "makepkg is required to regenerate .SRCINFO; run this script on Arch Linux (or a container that provides pacman)."
        else
            _msg error "Required tool not found: $tool"
        fi
        exit 1
    fi
done

CANONICAL_PKGBUILD="$ROOT_DIR/dev/build/pkg/PKGBUILD"
if [ ! -f "$CANONICAL_PKGBUILD" ]; then
    _msg error "Canonical PKGBUILD not found: $CANONICAL_PKGBUILD"
    exit 1
fi

TARBALL_SHA256="$(sha256sum -- "$TARBALL" | cut -d' ' -f1)"
if ! [[ "$TARBALL_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
    _msg error "Could not compute the sha256 of $TARBALL."
    exit 1
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/linuxtoys-aur.XXXXXX")"
cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# AUR SSH credentials
# ---------------------------------------------------------------------------
AUR_GIT_URL="${AUR_GIT_URL:-ssh://aur@aur.archlinux.org/linuxtoys-bin.git}"

setup_ssh() {
    local auth_dir
    auth_dir="$WORK_DIR/ssh"

    if [ -n "${AUR_KEY_FILE:-}" ] || [ -n "${AUR_KNOWN_HOSTS_FILE:-}" ]; then
        if [ -z "${AUR_KEY_FILE:-}" ] || [ -z "${AUR_KNOWN_HOSTS_FILE:-}" ]; then
            _msg error "AUR_KEY_FILE and AUR_KNOWN_HOSTS_FILE must be provided together."
            exit 1
        fi
        for file in "$AUR_KEY_FILE" "$AUR_KNOWN_HOSTS_FILE"; do
            if [ ! -r "$file" ]; then
                _msg error "AUR credential file is missing or unreadable: $file"
                exit 1
            fi
        done
        if ! command -v ssh-keygen >/dev/null 2>&1; then
            _msg error "ssh-keygen is required to validate AUR_KEY_FILE."
            exit 1
        fi

        install -d -m 700 "$auth_dir"

        # Accept both the raw private-key block and its base64 form: a
        # single-line secret survives secret storage and log masking intact.
        if grep -q -- '-----BEGIN .*PRIVATE KEY-----' "$AUR_KEY_FILE" 2>/dev/null; then
            tr -d '\r' <"$AUR_KEY_FILE" >"$auth_dir/aur"
        else
            if grep -Eq '^(ssh-|ecdsa-|sk-ssh-|sk-ecdsa-)' "$AUR_KEY_FILE"; then
                _msg error "AUR_KEY_FILE looks like a public key; provide the private key instead."
                exit 1
            fi
            if ! tr -d '\r' <"$AUR_KEY_FILE" | base64 -d 2>/dev/null | tr -d '\r' >"$auth_dir/aur"; then
                _msg error "AUR_KEY_FILE is neither a private-key block nor its base64 form."
                exit 1
            fi
        fi
        chmod 600 "$auth_dir/aur"
        if ! grep -q -- '-----BEGIN .*PRIVATE KEY-----' "$auth_dir/aur"; then
            _msg error "AUR_KEY_FILE did not decode to a private-key block (a public key cannot push)."
            exit 1
        fi
        if ! ssh-keygen -y -P '' -f "$auth_dir/aur" </dev/null >/dev/null 2>&1; then
            _msg error "AUR_KEY_FILE is not a usable unencrypted private SSH key (passphrase-protected keys cannot be used unattended)."
            exit 1
        fi

        tr -d '\r' <"$AUR_KNOWN_HOSTS_FILE" >"$auth_dir/known_hosts"
        if [ ! -s "$auth_dir/known_hosts" ]; then
            _msg error "AUR_KNOWN_HOSTS_FILE is empty."
            exit 1
        fi

        cat >"$auth_dir/config" <<EOF
Host aur.archlinux.org
    User aur
    IdentityFile "$auth_dir/aur"
    IdentitiesOnly yes
    BatchMode yes
    UserKnownHostsFile "$auth_dir/known_hosts"
    StrictHostKeyChecking yes
EOF
        chmod 600 "$auth_dir/config"
        export GIT_SSH_COMMAND="ssh -F \"$auth_dir/config\""
    fi
}
setup_ssh

export GIT_TERMINAL_PROMPT=0

# ---------------------------------------------------------------------------
# Update the AUR clone
# ---------------------------------------------------------------------------
AUR_DIR="$WORK_DIR/linuxtoys-bin"
_msg info "Cloning $AUR_GIT_URL ..."
if ! git clone --quiet "$AUR_GIT_URL" "$AUR_DIR"; then
    _msg error "Could not clone the AUR repository from $AUR_GIT_URL."
    exit 1
fi

EXISTING_VERSION=""
if [ -f "$AUR_DIR/PKGBUILD" ]; then
    EXISTING_PKGNAME="$(sed -n "s/^pkgname=['\"]\([^'\"]*\)['\"].*/\1/p" "$AUR_DIR/PKGBUILD" | head -n 1)"
    if [ -n "$EXISTING_PKGNAME" ] && [ "$EXISTING_PKGNAME" != "linuxtoys-bin" ]; then
        _msg error "Refusing to publish into a clone whose PKGBUILD is '$EXISTING_PKGNAME', not linuxtoys-bin."
        exit 1
    fi
    EXISTING_VERSION="$(sed -n "s/^pkgver=['\"]\([^'\"]*\)['\"].*/\1/p" "$AUR_DIR/PKGBUILD" | head -n 1)"
fi

if [ -n "$EXISTING_VERSION" ] && [ "$EXISTING_VERSION" != "$LT_VERSION" ]; then
    if command -v vercmp >/dev/null 2>&1; then
        ORDER="$(vercmp "$LT_VERSION" "$EXISTING_VERSION")"
    else
        LOWER="$(printf '%s\n%s\n' "$LT_VERSION" "$EXISTING_VERSION" | sort -V | head -n 1)"
        if [ "$LT_VERSION" = "$LOWER" ]; then
            ORDER=-1
        else
            ORDER=1
        fi
    fi
    if [ "$ORDER" -lt 0 ]; then
        _msg error "Refusing to publish $LT_VERSION over the newer AUR version $EXISTING_VERSION."
        exit 1
    fi
fi

_msg info "Generating the linuxtoys-bin PKGBUILD for $LT_VERSION ..."
sed \
    -e "s/^pkgname=.*/pkgname='linuxtoys-bin'/" \
    -e "s/^pkgver=.*/pkgver='$LT_VERSION'/" \
    -e "s/^conflicts=.*/conflicts=(linuxtoys)/" \
    -e "s/^sha256sums=.*/sha256sums=('$TARBALL_SHA256')/" \
    "$CANONICAL_PKGBUILD" >"$AUR_DIR/PKGBUILD"

# Fail closed if the canonical PKGBUILD ever changes shape: a silent sed
# no-op would otherwise publish the wrong package identity to the AUR.
for expected in \
    "pkgname='linuxtoys-bin'" \
    "pkgver='$LT_VERSION'" \
    "conflicts=(linuxtoys)" \
    "sha256sums=('$TARBALL_SHA256')"; do
    if ! grep -qxF -- "$expected" "$AUR_DIR/PKGBUILD"; then
        _msg error "Generated PKGBUILD is missing '$expected'; the canonical PKGBUILD changed unexpectedly."
        exit 1
    fi
done

_msg info "Regenerating .SRCINFO with makepkg ..."
if ! (
    cd "$AUR_DIR"
    makepkg --printsrcinfo >.SRCINFO
); then
    _msg error "makepkg could not generate .SRCINFO."
    exit 1
fi
if [ ! -s "$AUR_DIR/.SRCINFO" ]; then
    _msg error "makepkg produced an empty .SRCINFO."
    exit 1
fi
for expected in \
    "pkgbase = linuxtoys-bin" \
    $'\tpkgver = '"$LT_VERSION" \
    $'\tsha256sums = '"$TARBALL_SHA256"; do
    if ! grep -qxF -- "$expected" "$AUR_DIR/.SRCINFO"; then
        _msg error "Generated .SRCINFO is missing '$expected'."
        exit 1
    fi
done

cd "$AUR_DIR"
git add PKGBUILD .SRCINFO
if git diff --cached --quiet; then
    _msg info "linuxtoys-bin is already at $LT_VERSION with the current tarball hash; nothing to publish."
    exit 0
fi

_msg info "Changes to publish:"
git --no-pager diff --cached

if [ "$DRY_RUN" = "1" ] || [ "$DRY_RUN" = "true" ]; then
    _msg warning "Dry run: stopping before the commit and push."
    exit 0
fi

COMMIT_NAME="${AUR_COMMIT_NAME:-$(git config user.name 2>/dev/null || true)}"
COMMIT_EMAIL="${AUR_COMMIT_EMAIL:-$(git config user.email 2>/dev/null || true)}"
if [ -z "$COMMIT_NAME" ] || [ -z "$COMMIT_EMAIL" ]; then
    _msg error "No Git identity configured. Set AUR_COMMIT_NAME/AUR_COMMIT_EMAIL or configure user.name/user.email."
    exit 1
fi

git -c user.name="$COMMIT_NAME" -c user.email="$COMMIT_EMAIL" commit --quiet -m "update $LT_VERSION"

BRANCH="$(git symbolic-ref --short HEAD)"
_msg info "Pushing $BRANCH to $AUR_GIT_URL ..."
if ! git push origin "HEAD:$BRANCH"; then
    _msg error "The AUR push failed. The release itself is unaffected; re-run the failed workflow job after fixing the credentials."
    exit 1
fi

_msg info "Published linuxtoys-bin $LT_VERSION to the AUR."

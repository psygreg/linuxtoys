#!/usr/bin/env bash
# Submit a LinuxToys source RPM to COPR.
#
# Usage:
#   bash submit.sh <version> <src.rpm> [--dry-run] [--wait]
#
# The source RPM is the architecture-independent artifact produced by
# dev/build/copr/build.sh (and by the release workflow's x86_64 rpm leg).
# COPR rebuilds it for every chroot enabled on the project. Unless --wait is
# given, the script submits the build and returns without monitoring it, so a
# slow COPR build cannot hold the release run; --wait is available for local
# verification.
#
# Environment:
#   COPR_CONFIG_6M    The ~/.config/copr contents (raw INI or its base64
#                     form). This is the repository secret used by the
#                     release workflow.
#   COPR_CONFIG_FILE  Alternative to COPR_CONFIG_6M: path to an existing
#                     copr-cli configuration file.
#   COPR_PROJECT      COPR project to build in (default psygreg/linuxtoys).
#   COPR_DRY_RUN      Set to 1/true to print the command without submitting.
#
# Requires: copr-cli and rpm (run this in the Fedora container); base64/grep
# for the environment-provided configuration.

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
    echo "Usage: $0 <version> <src.rpm> [--dry-run] [--wait]" >&2
    echo "Example: $0 7.2026.1205.0 .out/rpm/SRPMS/linuxtoys-7.2026.1205.0-1.src.rpm" >&2
}

if [ "$#" -lt 2 ]; then
    usage
    exit 1
fi

LT_VERSION="$1"
SRPM="$2"
shift 2

DRY_RUN="${COPR_DRY_RUN:-0}"
WAIT=0

for arg in "$@"; do
    case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --wait) WAIT=1 ;;
    --nowait) WAIT=0 ;;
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

if [ ! -f "$SRPM" ]; then
    _msg error "Source RPM not found: $SRPM"
    exit 1
fi
if [[ "$SRPM" != *.src.rpm ]]; then
    _msg error "Expected a .src.rpm, got $(basename -- "$SRPM")."
    exit 1
fi

for tool in copr-cli rpm; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        _msg error "Required tool not found: $tool (run this script in the Fedora container; install copr-cli and rpm if missing)."
        exit 1
    fi
done

COPR_PROJECT="${COPR_PROJECT:-psygreg/linuxtoys}"
if ! [[ "$COPR_PROJECT" =~ ^[A-Za-z0-9@._+:/-]+$ ]]; then
    _msg error "Invalid COPR project '$COPR_PROJECT'."
    exit 1
fi

# The workflow builds this exact NVR; refuse a mismatched artifact instead of
# publishing it to the public project.
SRPM_NAME="$(rpm -qp --qf '%{NAME}' "$SRPM" 2>/dev/null || true)"
SRPM_VERSION="$(rpm -qp --qf '%{VERSION}' "$SRPM" 2>/dev/null || true)"
if [ "$SRPM_NAME" != "linuxtoys" ] || [ "$SRPM_VERSION" != "$LT_VERSION" ]; then
    _msg error "Unexpected source RPM: name='$SRPM_NAME' version='$SRPM_VERSION' (expected linuxtoys $LT_VERSION)."
    exit 1
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/linuxtoys-copr.XXXXXX")"
cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

CONFIG_PATH=""
if [ -n "${COPR_CONFIG_FILE:-}" ]; then
    if [ ! -r "$COPR_CONFIG_FILE" ]; then
        _msg error "COPR_CONFIG_FILE is missing or unreadable: $COPR_CONFIG_FILE"
        exit 1
    fi
    CONFIG_PATH="$COPR_CONFIG_FILE"
elif [ -n "${COPR_CONFIG_6M:-}" ]; then
    CONFIG_PATH="$WORK_DIR/copr"
    # Accept both the raw *.config/copr file and its base64 form: a one-line
    # secret survives secret storage and log masking intact.
    if printf '%s' "$COPR_CONFIG_6M" | grep -Eq '^[[:space:]]*\[copr-cli\]'; then
        printf '%s\n' "$COPR_CONFIG_6M" | tr -d '\r' >"$CONFIG_PATH"
    else
        if ! printf '%s' "$COPR_CONFIG_6M" | tr -d '\r' | base64 -d 2>/dev/null >"$CONFIG_PATH"; then
            _msg error "COPR_CONFIG_6M is neither a copr-cli config nor its base64 form."
            exit 1
        fi
        tr -d '\r' <"$CONFIG_PATH" >"$CONFIG_PATH.tmp"
        mv "$CONFIG_PATH.tmp" "$CONFIG_PATH"
    fi
    chmod 600 "$CONFIG_PATH"
else
    _msg error "No COPR credentials: set COPR_CONFIG_6M or COPR_CONFIG_FILE."
    exit 1
fi

validate_config() {
    local file="$1" key
    if ! grep -Eq '^[[:space:]]*\[copr-cli\][[:space:]]*$' "$file"; then
        _msg error "The COPR configuration has no [copr-cli] section."
        exit 1
    fi
    for key in username login token; do
        if ! grep -Eq "^[[:space:]]*${key}[[:space:]]*=" "$file"; then
            _msg error "The COPR configuration is missing '$key'."
            exit 1
        fi
    done
}
validate_config "$CONFIG_PATH"

CMD=(copr-cli --config "$CONFIG_PATH" build)
if [ "$WAIT" != "1" ]; then
    CMD+=(--nowait)
fi
CMD+=("$COPR_PROJECT" "$SRPM")

if [ "$DRY_RUN" = "1" ] || [ "$DRY_RUN" = "true" ]; then
    printf 'Dry run:'
    printf ' %q' "${CMD[@]}"
    printf '\n'
    exit 0
fi

_msg info "Submitting $(basename -- "$SRPM") to COPR project $COPR_PROJECT ..."
if ! "${CMD[@]}"; then
    _msg error "copr-cli could not submit the build."
    exit 1
fi

if [ "$WAIT" = "1" ]; then
    _msg info "COPR build monitoring finished; see the output above for the build result."
else
    _msg info "COPR build submitted (asynchronous). Track it at https://copr.fedorainfracloud.org/coprs/${COPR_PROJECT}/builds/"
fi

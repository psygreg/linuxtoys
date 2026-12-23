#!/bin/bash
header() {
	echo "  _      _               _______               "
	echo " | |    (_)             |__   __|              "
	echo " | |     _ _ __  _   ___  _| | ___  _   _ ___  "
	echo " | |    | | '_ \| | | \ \/ / |/ _ \| | | / __| "
	echo " | |____| | | | | |_| |>  <| | (_) | |_| \__ \ "
	echo " |______|_|_| |_|\__,_/_/\_\_|\___/ \__, |___/ "
	echo "                                     __/ |     "
	echo "                                    |___/      "
	echo "                QUICK-INSTALLER                "
	echo
}

info() { printf "\e[0;32m[INFO]\e[m %s\n" "${1}"; exit 0; }

error() { printf "\e[0;31m[ERROR]\e[m %s\n" "${1}"; exit 1; }

# Progress/warning printers that do not end the run (info exits by design).
# _lt-namespaced: install.sh is also sourced into the background updater's
# shell, where linuxtoys.bash already defines info/warn/error.
_lt_note() { printf "\e[0;36m[INFO]\e[m %s\n" "${1}"; }

_lt_warn() { printf "\e[0;33m[WARN]\e[m %s\n" "${1}"; }

# Drop AppImage-mounted data directories from a colon-separated XDG dir list.
# quick-sharun prepends $APPDIR/share (under /tmp/.mount_* for a mounted
# AppImage) to XDG_DATA_DIRS; an elevated or host command reading every entry
# for dconf/profile/user hits a FUSE mount only readable by its mounter and
# logs "dconf-WARNING ... Permission denied". Mirrors
# _lt_filter_appimage_dirs in p3/libs/linuxtoys.bash.
_lti_filter_appimage_dirs () {
	local _value="${1-}" _entry _out=""
	local -a _parts=()

	IFS=: read -r -a _parts <<< "$_value"
	for _entry in "${_parts[@]}"; do
		[ -n "$_entry" ] || continue
		case "$_entry" in
			/tmp/.mount_*) continue ;;
		esac
		if [ -n "${APPDIR:-}" ]; then
			case "$_entry" in
				"$APPDIR"|"$APPDIR"/*) continue ;;
			esac
		fi
		if [ -n "${SHARUN_DIR:-}" ]; then
			case "$_entry" in
				"$SHARUN_DIR"|"$SHARUN_DIR"/*) continue ;;
			esac
		fi
		_out="${_out:+$_out:}$_entry"
	done
	printf '%s' "$_out"
}

# Run a host program without the AppImage shim environment.
#
# The LinuxToys AppImage puts quick-sharun's bwrap wrapper at $APPDIR/bin/bwrap
# and prepends $APPDIR/bin to PATH. Flatpak builds that resolve bubblewrap from
# PATH (Solus builds it with -Dsystem_bubblewrap=bwrap) pick that wrapper up
# instead of the host bwrap; the wrapper injects `--setenv PATH <AppImage
# PATH>` into the sandbox, so /app/bin is no longer searched and every
# `flatpak run` dies with "bwrap: execvp <command>: No such file or directory".
# Drop the AppImage mount from PATH and the sharun variables for the call.
# NATIVE installs never set APPDIR/SHARUN_DIR, so this is a no-op there.
# Mirrors _lt_host_exec in p3/libs/linuxtoys.bash (install.sh is also used
# standalone, before that library is available).
_lt_host_exec () {
	local _entry _path="" _xdg_dirs=""
	local -a _parts=() _kept=() _env_args=()

	if [ -z "${APPDIR:-}" ] && [ -z "${SHARUN_DIR:-}" ] &&
		[[ ${XDG_DATA_DIRS:-} != *"/.mount_"* ]]; then
		"$@"
		return $?
	fi

	IFS=: read -r -a _parts <<< "${PATH:-}"
	for _entry in "${_parts[@]}"; do
		[ -n "$_entry" ] || continue
		if [ -n "${APPDIR:-}" ] &&
			{ [ "$_entry" = "$APPDIR" ] || [[ $_entry == "$APPDIR"/* ]]; }; then
			continue
		fi
		if [ -n "${SHARUN_DIR:-}" ] &&
			{ [ "$_entry" = "$SHARUN_DIR" ] || [[ $_entry == "$SHARUN_DIR"/* ]]; }; then
			continue
		fi
		_kept+=("$_entry")
	done
	for _entry in "${_kept[@]}"; do
		_path="${_path:+$_path:}$_entry"
	done

	_env_args=(
		env -u APPDIR -u SHARUN_DIR -u ARGV0 -u APPIMAGE -u APPIMAGE_EXTRACT_AND_RUN
		-u LD_LIBRARY_PATH -u LD_PRELOAD -u LD_AUDIT -u PYTHONHOME -u PYTHONPATH
	)
	_xdg_dirs="$(_lti_filter_appimage_dirs "${XDG_DATA_DIRS:-}")"
	if [ -n "$_xdg_dirs" ]; then
		_env_args+=(XDG_DATA_DIRS="$_xdg_dirs")
	else
		_env_args+=(-u XDG_DATA_DIRS)
	fi
	_env_args+=(PATH="$_path")
	"${_env_args[@]}" "$@"
}

# ---------------------------------------------------------------------------
# Polkit-first privilege escalation.
#
# The app core authenticates through polkit first: pkexec starts a short-lived
# root broker (app/privilege_session.py) that retains the authorization for a
# sliding timeout, and sudo is only the compatibility fallback. This installer
# also runs before that core exists — a fresh install, the TUI update pipe, or
# an update from a release predating the broker — so it carries the same
# dispatcher and stages the release's privilege client when no inherited
# polkit-first sudo function is available. When the client reports that no
# polkit session can be opened (exit 3), the real sudo command keeps its
# normal prompt as the fallback; a cancelled polkit prompt (exit 4) is final.
# ---------------------------------------------------------------------------

# pkexec locations the app client accepts, including NixOS' wrapper dir.
_lti_polkit_available () {
	local _pkexec="${LINUXTOYS_PKEXEC:-}" _candidate

	if [ -n "$_pkexec" ]; then
		[ -x "$_pkexec" ]
		return
	fi
	for _candidate in /usr/bin/pkexec /run/wrappers/bin/pkexec; do
		if [ -x "$_candidate" ]; then
			return 0
		fi
	done
	command -v pkexec >/dev/null 2>&1
}

# The host's sudo-compatible binary, including run0 wrappers that install no
# `sudo` symlink. type -P ignores the sudo function defined below.
_lti_real_sudo_path () {
	local _path

	_path=$(type -P sudo 2>/dev/null) || _path=""
	if [ -z "$_path" ]; then
		_path=$(type -P run0-sudo 2>/dev/null) \
			|| _path=$(type -P run0-sudo-shim 2>/dev/null) \
			|| _path=""
	fi
	printf '%s\n' "$_path"
}

# Escalate one command: a cached sudo ticket first (it is already an
# authorization), then the polkit broker, then the real sudo fallback.
_lti_priv_sudo () {
	local _real_sudo _status

	if [ "$(id -u)" -eq 0 ]; then
		"$@"
		return $?
	fi

	_real_sudo=$(_lti_real_sudo_path)
	if [ -n "$_real_sudo" ] && "$_real_sudo" -n true 2>/dev/null; then
		"$_real_sudo" "$@"
		return $?
	fi

	if [ -n "${_lti_priv_client_path:-}" ] &&
		command -v python3 >/dev/null 2>&1; then
		python3 "$_lti_priv_client_path" sudo -- "$@"
		_status=$?
		case "$_status" in
			0) return 0 ;;
			3) ;; # no polkit session: fall through to the sudo fallback
			4)
				printf 'sudo: authentication cancelled\n' >&2
				return 126
				;;
			*) return "$_status" ;;
		esac
	fi

	if [ -n "$_real_sudo" ]; then
		"$_real_sudo" "$@"
		return $?
	fi
	printf 'sudo: no administrative authentication method is available\n' >&2
	return 1
}

# Adopt the app core's exported sudo function when present: every current
# GUI/background updater path already sources linuxtoys.bash, whose sudo is
# polkit-first. Only a standalone/TUI/legacy-update run gets this installer's
# dispatcher.
if ! declare -F sudo >/dev/null 2>&1; then
	sudo () { _lti_priv_sudo "$@"; }
	_lti_priv_own_sudo=1
fi

# Resolve (or fetch) the app's privilege client used by the dispatcher. A
# failed fetch is never fatal: the dispatcher simply keeps the sudo fallback.
_lti_priv_prepare () {
	local _candidate _dir _file

	_lti_priv_client_path=""
	# An inherited sudo function is already the app's polkit implementation.
	if [ "${_lti_priv_own_sudo:-0}" != "1" ]; then
		return 0
	fi
	if [ "${LINUXTOYS_PRIV_DISABLE:-0}" = "1" ]; then
		return 0
	fi

	_candidate="${LINUXTOYS_PRIV_CLIENT:-}"
	if [ -n "$_candidate" ] && [ -f "$_candidate" ] &&
		[ -f "${_candidate%/*}/privilege_session.py" ]; then
		_lti_priv_client_path=$_candidate
		return 0
	fi
	# Prefer the release-pinned pair so the installer runs the same broker
	# code as the release it is about to install, not an older installed
	# tree. A local checkout has no revision and resolves its own pair below.
	if [ -n "${_release_revision:-}" ] && _lti_polkit_available; then
		mkdir -p "$_architecture_work/app" || return 0
		for _file in privilege_client.py privilege_session.py; do
			_candidate="$_architecture_work/app/$_file"
			[ -f "$_candidate" ] && continue
			if ! curl -fsSL \
				"https://raw.githubusercontent.com/psygreg/linuxtoys/${_release_revision}/p3/app/${_file}" \
				-o "$_candidate"; then
				rm -f "$_candidate"
				return 0
			fi
		done
		_lti_priv_client_path="$_architecture_work/app/privilege_client.py"
		return 0
	fi
	# The staged app dir (trusted checkout) and the installed app are the
	# fallbacks when no release revision is available.
	for _dir in "${_architecture_cli%/*}" "${SCRIPT_DIR:-}/app"; do
		[ -n "$_dir" ] || continue
		if [ -f "$_dir/privilege_client.py" ] &&
			[ -f "$_dir/privilege_session.py" ]; then
			_lti_priv_client_path="$_dir/privilege_client.py"
			return 0
		fi
	done
	return 0
}

# ---------------------------------------------------------------------------
# Native package-manager guard.
#
# install.sh drives the distribution's package manager directly, both as the
# one-shot installer and as the self-updater's payload (the app pipes this
# file into bash), so LinuxToys' own runtime guards — the package_guard
# preflight and libs/packages.bash's per-manager lock trios — are not around
# when it runs. The same postures are inlined here, mirroring packages.bash:
# a bounded wait for a running manager, stale-lock recovery for pacman (the
# only manager whose lock file outlives its process and blocks new
# transactions on existence alone), and transaction wrappers that stand by
# for a manager that starts between the guard and the call instead of
# surfacing an opaque lock failure.
# ---------------------------------------------------------------------------

LT_GUARD_TIMEOUT=300
LT_GUARD_TIMEOUT_MSG="Another package operation is still running and is taking too long. Please wait for the ongoing operation to finish, then try again."

# fd-link lines under /proc, elevated when a cached sudo ticket is already
# held (root-owned holders — pacman, pamac-daemon, packagekitd,
# unattended-upgr — are invisible to an unprivileged scan); with no ticket
# available the plain scan keeps the best-effort behavior, and the
# named-process checks in the busy checks below still catch those holders.
_lt_lock_fd_links () {
	if [ "$(id -u)" -eq 0 ]; then
		find /proc/[0-9]*/fd -maxdepth 1 -type l -printf '%l\n' 2>/dev/null || true
	elif sudo -n true >/dev/null 2>&1; then
		sudo -n find /proc/[0-9]*/fd -maxdepth 1 -type l -printf '%l\n' 2>/dev/null || true
	else
		find /proc/[0-9]*/fd -maxdepth 1 -type l -printf '%l\n' 2>/dev/null || true
	fi
}

# Whether the lock paths matching $1 are verifiably held open by a live
# process right now. A lock file merely existing is stale evidence (a crash
# leftover); this is the fd-link test packages.bash and
# package_guard._lock_actively_held use.
_lt_lock_held () {
	_lt_lock_fd_links | grep -Eq "$1"
}

_lt_pacman_lock_held () { _lt_lock_held '^/var/lib/pacman/db\.lck( \(deleted\))?$'; }
_lt_deb_lock_held () { _lt_lock_held '^(/var/lib/dpkg/lock(-frontend)?|/var/lib/apt/lists/lock|/var/cache/apt/archives/lock)( \(deleted\))?$'; }
_lt_dnf_lock_held () { _lt_lock_held '^(/var/lib/dnf/rpmdb\.lock|/run/dnf\.pid|/var/lib/dnf/lock)( \(deleted\))?$'; }
_lt_zypp_lock_held () { _lt_lock_held '^(/run/zypp\.pid|/var/run/zypp\.pid)( \(deleted\))?$'; }

# Name of a running manager of the family, else false. Transaction tools are
# proof of a transaction on their own; resident daemons (alive whenever a
# software centre or an auto-update timer is installed) only count while they
# plausibly hold the package lock.
_lt_arch_busy () {
	local _name
	for _name in pacman paru pamac yay; do
		if pgrep -x "$_name" >/dev/null 2>&1; then
			echo "$_name"
			return 0
		fi
	done
	if pgrep -x pamac-daemon >/dev/null 2>&1 && [ -e /var/lib/pacman/db.lck ]; then
		echo "pamac-daemon"
		return 0
	fi
	return 1
}

_lt_deb_busy () {
	local _name
	for _name in apt apt-get dpkg dpkg-deb pkcon; do
		if pgrep -x "$_name" >/dev/null 2>&1; then
			echo "$_name"
			return 0
		fi
	done
	for _name in unattended-upgr apt.systemd.dai packagekitd apt-key; do
		if pgrep -x "$_name" >/dev/null 2>&1 && _lt_deb_lock_held; then
			echo "$_name"
			return 0
		fi
	done
	return 1
}

_lt_dnf_busy () {
	local _name
	for _name in dnf dnf5 yum; do
		if pgrep -x "$_name" >/dev/null 2>&1; then
			echo "$_name"
			return 0
		fi
	done
	if pgrep -x dnf-automatic >/dev/null 2>&1 && _lt_dnf_lock_held; then
		echo "dnf-automatic"
		return 0
	fi
	return 1
}

_lt_zypp_busy () {
	if pgrep -x zypper >/dev/null 2>&1; then
		echo "zypper"
		return 0
	fi
	if pgrep -x zypp-refresh >/dev/null 2>&1 && _lt_zypp_lock_held; then
		echo "zypp-refresh"
		return 0
	fi
	return 1
}

# Bounded wait ($1 = busy-check function name) for the running manager to go
# idle. Returns 1 when a manager is still running after LT_GUARD_TIMEOUT.
_lt_busy_wait () {
	local _check="$1" _manager _waited=0
	if ! _manager=$("$_check"); then
		return 0
	fi
	_lt_warn "Another package operation (${_manager}) is in progress. Waiting for it to finish..."
	while _manager=$("$_check"); do
		if [ "$_waited" -ge "$LT_GUARD_TIMEOUT" ]; then
			return 1
		fi
		sleep 3
		_waited=$((_waited + 3))
	done
	return 0
}

# Bounded standby for a lock still held after the busy-wait (a live holder
# the manager list cannot name — an AUR helper or another libalpm/zypp
# client). Returns 1 when the holder outlasted LT_GUARD_TIMEOUT.
_lt_lock_standby () {
	local _check="$1" _waited=0
	while "$_check"; do
		if [ "$_waited" -ge "$LT_GUARD_TIMEOUT" ]; then
			return 1
		fi
		sleep 3
		_waited=$((_waited + 3))
	done
	return 0
}

# Stale-pacman-lock recovery: alpm refuses new transactions while db.lck
# exists even when nothing holds it, so a crash leftover must be removed
# rather than failing every call below until it is cleaned up by hand.
# Returns 1 when there is no leftover to recover.
_lt_stale_pacman_recovery () {
	[ -f /var/lib/pacman/db.lck ] || return 1
	# The caller waits out verifiably live holders before this runs, so a
	# lock file that still exists is a crash leftover, never a live hold.
	_lt_warn "Stale pacman lock detected. Removing /var/lib/pacman/db.lck"
	if ! sudo rm -f /var/lib/pacman/db.lck; then
		error "Failed to remove stale lock. Run: sudo rm /var/lib/pacman/db.lck"
	fi
}

# Run "$@" as one native package-manager transaction with the runners'
# guard+retry recovery (mirrors libs/packages.bash's *_transaction trios):
# wait out a manager that is already running, recover the family's
# crash-leftover lock where it has one (pacman), and on a lock-refused
# attempt stand by for the holder and re-run instead of surfacing an opaque
# lock failure.
#
# Contract:
#   0        transaction completed
#   nonzero  failed on its own; the caller's error path applies
#   exit 1   a holder outlasted the bounded waits (the timeout message)
_lt_transaction () {
	local _busy="$1" _lock="$2" _stale="$3"
	shift 3

	if ! _lt_busy_wait "$_busy"; then
		error "$LT_GUARD_TIMEOUT_MSG"
	fi
	if "$_lock"; then
		# A live holder the manager list cannot name: stand by for it before
		# the first attempt instead of costing that attempt a lock error.
		_lt_note "Another package operation is in progress. Waiting for it to finish..."
		if ! _lt_lock_standby "$_lock"; then
			error "$LT_GUARD_TIMEOUT_MSG"
		fi
	fi
	if [ -n "$_stale" ]; then
		"$_stale"
	fi
	while true; do
		local _status=0
		"$@" || _status=$?
		if [ "$_status" -eq 0 ]; then
			return 0
		fi
		if "$_lock" || "$_busy" >/dev/null 2>&1; then
			if ! _lt_busy_wait "$_busy"; then
				error "$LT_GUARD_TIMEOUT_MSG"
			fi
			if "$_lock"; then
				_lt_note "Another package operation is in progress. Waiting for it to finish..."
				if ! _lt_lock_standby "$_lock"; then
					error "$LT_GUARD_TIMEOUT_MSG"
				fi
			fi
			# The standby exits only once the lock is free; retry below.
		elif [ -n "$_stale" ] && "$_stale"; then
			# A crash leftover between the entry recovery and this call:
			# the same verified removal, not a live hold.
			:
		else
			# Not attributable to a lock: the caller's own error path applies,
			# with the same status a bare call would have produced.
			return "$_status"
		fi
	done
}

pacman_transaction () {
	_lt_transaction _lt_arch_busy _lt_pacman_lock_held _lt_stale_pacman_recovery "$@"
}

# The apt family keeps no stale branch: dpkg locks are fcntl-held and
# released when their holder dies.
apt_transaction () {
	_lt_transaction _lt_deb_busy _lt_deb_lock_held '' "$@"
}

# dnf, and yum on hosts without dnf.
dnf_transaction () {
	_lt_transaction _lt_dnf_busy _lt_dnf_lock_held '' "$@"
}

# YaST and KDE's update applet hold the zypp lock like any other client; the
# fd standby covers a holder the manager list cannot name.
zypper_transaction () {
	_lt_transaction _lt_zypp_busy _lt_zypp_lock_held '' "$@"
}

# ---------------------------------------------------------------------------
# Installed-state gate and repair.
#
# The handlers below drive the package manager with this release's asset,
# but a manager asked to install the very version it already has silently
# no-ops: apt reports "already the newest version", dnf/yum have nothing to
# do for a same-version local install, and pamac skips the build of an
# up-to-date package. A third-party package operation can then delete a
# package-owned file — another vendor's "legacy files cleanup" removed the
# LinuxToys desktop entry exactly this way (discussion #1500) — and a
# rerun of install.sh still ended in "LinuxToys installed or updated!"
# with the damage left in place.
#
# When the installed version already equals this release's tag, the gate
# below verifies the installation with the package manager's own integrity
# check instead: an intact installation exits as "already installed and up
# to date", and a damaged one is reinstalled with the handler's repair
# semantics (_lt_repair: apt --reinstall, dnf/yum reinstall, a removal
# before the pamac build). Older installations keep the plain update path;
# newer, foreign or undetectable installations keep the legacy behavior.
# LINUXTOYS_REINSTALL=1 forces the clean reinstall of an intact
# same-version installation.
# ---------------------------------------------------------------------------

# The installed Arch-family LinuxToys package as "name version" — the
# release package 'linuxtoys' or the AUR prebuilt 'linuxtoys-bin' — or
# rc 1 when neither is installed.
_lt_arch_installed () {
	local out
	out=$(pacman -Q linuxtoys 2>/dev/null) || true
	if [ -n "$out" ]; then
		printf '%s\n' "$out"
		return 0
	fi
	out=$(pacman -Q linuxtoys-bin 2>/dev/null) || true
	if [ -n "$out" ]; then
		printf '%s\n' "$out"
		return 0
	fi
	return 1
}

# Print the AppImage paths referenced by one desktop entry's TryExec/Exec.
# Gear Lever wraps the real executable in an `env VAR=...` command and may
# quote a path containing spaces, so match the .appimage token itself instead
# of assuming argv[1] is the path; a LinuxToys fallback entry uses the plain
# path.
_lt_appimage_entry_paths () {
	local entry="$1" key exec_line path
	[ -f "$entry" ] || return 0
	for key in TryExec Exec; do
		exec_line=$(grep -m1 -h "^${key}=" "$entry" 2>/dev/null) || continue
		[ -n "$exec_line" ] || continue
		exec_line=${exec_line#*=}
		path=$(printf '%s\n' "$exec_line" |
			grep -oiE "\"[^\"]*\.appimage\"|'[^']*\.appimage'|[^[:space:]]*\.appimage" |
			head -n1) || true
		[ -n "$path" ] || continue
		path=${path%\"}
		path=${path#\"}
		path=${path%\'}
		path=${path#\'}
		# An env assignment can carry the .appimage token before the real
		# executable (APPIMAGE=/path/appimage /path/appimage).
		if [[ $path != /* && $path == *=* ]]; then
			path=${path#*=}
			path=${path%\"}
			path=${path#\"}
			path=${path%\'}
			path=${path#\'}
		fi
		printf '%s\n' "$path"
	done
	return 0
}

# AppImage paths referenced by installed LinuxToys desktop entries (user
# entries first). Gear Lever, the AppImage route's integrator, points the
# entry's Exec at the integrated file itself.
_lt_appimage_paths () {
	local dir entry path
	for dir in "${HOME}/.local/share/applications" /usr/share/applications; do
		[ -d "$dir" ] || continue
		while IFS= read -r entry; do
			[ -n "$entry" ] || continue
			while IFS= read -r path; do
				case "${path,,}" in
					*linuxtoys*)
						printf '%s\n' "$path"
						break
						;;
				esac
			done < <(_lt_appimage_entry_paths "$entry")
		done < <(grep -ils -- 'linuxtoys' "$dir"/*.desktop 2>/dev/null)
	done
	return 0
}

# Drop the user-level launch artifacts that reference one AppImage path.
# Gear Lever removes its own entry when it successfully removes an AppImage;
# LinuxToys fallback integrations are not known to Gear Lever, so the desktop
# entry and ~/.local/bin link must be scrubbed here after the file is removed.
# Compare the parsed path exactly: AppImage names are versioned and one version
# can be a prefix of another (7.12.1 vs 7.12.10), so a substring match could
# delete the launcher that was just installed.
_lt_appimage_cleanup_artifacts () {
	local target="$1" entry link link_target reference matched
	local applications_dir="${HOME}/.local/share/applications"
	[ -n "$target" ] || return 0

	if [ -d "$applications_dir" ]; then
		for entry in "$applications_dir"/*.desktop; do
			[ -f "$entry" ] || continue
			matched=0
			while IFS= read -r reference; do
				[ "$reference" = "$target" ] && { matched=1; break; }
			done < <(_lt_appimage_entry_paths "$entry")
			if [ "$matched" -eq 1 ]; then
				rm -f -- "$entry" || return 1
			fi
		done
		command -v update-desktop-database >/dev/null 2>&1 &&
			update-desktop-database "$applications_dir" >/dev/null 2>&1 || true
	fi

	if [ -d "${HOME}/.local/bin" ]; then
		for link in "${HOME}/.local/bin"/*; do
			[ -L "$link" ] || continue
			link_target=$(readlink -f -- "$link" 2>/dev/null) || continue
			[ "$link_target" = "$target" ] || continue
			rm -f -- "$link" || return 1
		done
	fi
	return 0
}

# All known LinuxToys AppImage paths: launcher references plus unintegrated
# files in the managed folder. Deduplicated, existing paths only.
_lt_appimage_installed_paths () {
	local path
	local -A seen=()
	while IFS= read -r path; do
		[ -n "$path" ] || continue
		[ -e "$path" ] || [ -L "$path" ] || continue
		[ -n "${seen[$path]:-}" ] && continue
		seen[$path]=1
		printf '%s\n' "$path"
	done < <(
		_lt_appimage_paths
		find "${HOME}/AppImages" -maxdepth 1 -type f -iname 'linuxtoys*.AppImage' -print 2>/dev/null || true
	)
}

# Remove any LinuxToys AppImage that appeared after the existing installation
# was snapshotted (the argument names an associative array holding those known
# paths). Used only after a failed or unverifiable integration, so the previous
# working installation is never touched.
_lt_appimage_drop_unverified () {
	local -n _known="$1"
	local _candidate
	while IFS= read -r _candidate; do
		[ -n "$_candidate" ] || continue
		[ -n "${_known[$_candidate]:-}" ] && continue
		_lt_note "Cleaning up incomplete integration: ${_candidate}"
		_lt_appimage_cleanup_artifacts "$_candidate" >/dev/null 2>&1 || true
		if [ -e "$_candidate" ] || [ -L "$_candidate" ]; then
			rm -f -- "$_candidate" || true
		fi
	done < <(_lt_appimage_installed_paths)
}

# The release version baked into the referenced AppImage file names
# (LinuxToys-<version>-<arch>.AppImage), or rc 1 when the entries reference
# no single parseable version.
_lt_appimage_version () {
	local path base version
	local -A seen=()
	local -a paths versions=()
	mapfile -t paths < <(_lt_appimage_paths)
	[ "${#paths[@]}" -gt 0 ] || return 1
	for path in "${paths[@]}"; do
		base=${path##*/}
		base=${base%.*}
		version=${base#*-}
		version=${version%-*}
		[[ $version =~ ^[0-9]+(\.[0-9]+)*$ ]] || continue
		if [ -n "${seen[$version]:-}" ]; then
			continue
		fi
		seen[$version]=1
		versions+=("$version")
	done
	[ "${#versions[@]}" -eq 1 ] || return 1
	printf '%s\n' "${versions[0]}"
	return 0
}

# Compare two versions as plain dotted numbers, right-padded with zeros.
# Prints -1|0|1 (first versus second) and returns 0; returns 1 when either
# side is not comparable, so the caller can fall back to the legacy path.
# Debian epochs/revisions and Arch release numbers are not the release
# version and are stripped first.
_lt_version_cmp () {
	local a b i x y
	a=${1-} a=${a#v} a=${a##*:} a=${a%%-*} a=${a%%~*}
	b=${2-} b=${b#v} b=${b##*:} b=${b%%-*} b=${b%%~*}
	[[ $a =~ ^[0-9]+(\.[0-9]+)*$ ]] || return 1
	[[ $b =~ ^[0-9]+(\.[0-9]+)*$ ]] || return 1
	local -a A=() B=()
	IFS=. read -r -a A <<< "$a"
	IFS=. read -r -a B <<< "$b"
	for ((i = 0; i < ${#A[@]} || i < ${#B[@]}; i++)); do
		x=${A[i]:-0}
		y=${B[i]:-0}
		if [ "$x" -lt "$y" ]; then
			printf '%s\n' -1
			return 0
		fi
		if [ "$x" -gt "$y" ]; then
			printf '%s\n' 1
			return 0
		fi
	done
	printf '%s\n' 0
	return 0
}

# Installed version of the LinuxToys package for the resolved route, or
# rc 1 when no installation this route manages can be detected (not
# installed, installed through another route, or no parseable version).
_lt_installed_version () {
	local out
	case "${_route_handler:-}" in
	osdeb)
		out=$(dpkg-query -W -f='${Version}\n' linuxtoys 2>/dev/null) || true
		;;
	osrpm|ossuse)
		out=$(rpm -q --qf '%{VERSION}\n' linuxtoys 2>/dev/null) || true
		;;
	osarch)
		out=$(_lt_arch_installed 2>/dev/null) || true
		out=${out##* }
		;;
	manjaro)
		out=$(pacman -Q linuxtoys-bin 2>/dev/null) || true
		out=${out##* }
		;;
	osappimage)
		out=$(_lt_appimage_version 2>/dev/null) || true
		;;
	*)
		return 1
		;;
	esac
	[ -n "$out" ] || return 1
	printf '%s\n' "$out"
	return 0
}

# Whether the integrated LinuxToys AppImage is damaged: a launcher references
# a missing, non-executable or empty file. Prints nothing; returns 0 when
# damaged, 1 when intact. The callers run it only after _lt_appimage_version
# proved an AppImage present.
_lt_appimage_install_damaged () {
	local path
	local -a paths=()
	mapfile -t paths < <(_lt_appimage_paths)
	if [ "${#paths[@]}" -eq 0 ]; then
		return 0
	fi
	for path in "${paths[@]}"; do
		if [ ! -f "$path" ] || [ ! -x "$path" ] || [ ! -s "$path" ]; then
			return 0
		fi
	done
	return 1
}

# Whether the installed LinuxToys package of the resolved route is damaged:
# package-owned files missing or altered. Prints nothing; returns 0 when
# damaged, 1 when intact or unverifiable. The callers run it only after
# _lt_installed_version proved the package present.
_lt_install_damaged () {
	local out rc flags pkg
	case "${_route_handler:-}" in
	osdeb)
		# Every file the package owns must still exist.
		while IFS= read -r pkg; do
			if [ -n "$pkg" ] && [ ! -e "$pkg" ]; then
				return 0
			fi
		done < <(dpkg-query -L linuxtoys 2>/dev/null)
		# dpkg's own md5 verification for altered files; rc 1 means the
		# verification failed, while older dpkg builds without --verify
		# (rc 2 or a missing binary) leave the existence scan above alone.
		rc=0
		dpkg --verify linuxtoys >/dev/null 2>&1 || rc=$?
		if [ "$rc" -eq 1 ]; then
			return 0
		fi
		return 1
		;;
	osrpm|ossuse)
		# rpm reports benign metadata drift (mtime, user, group) the same
		# way as real damage; only presence, content, size, mode and
		# symlink failures count. LC_ALL=C keeps the report format
		# parseable everywhere.
		out=$(LC_ALL=C rpm -V linuxtoys 2>/dev/null)
		rc=$?
		if [ "$rc" -eq 0 ]; then
			return 1
		fi
		while IFS= read -r flags; do
			if [ -z "$flags" ]; then
				continue
			fi
			flags=${flags%%[[:space:]]*}
			# rpm -V flags: size, mode, md5, device, symlink at fixed
			# positions; "missing" (or the all-unknown mask) means the
			# file is gone.
			case "$flags" in
				S*|?M*|??5*|???D*|????L*|'?????'*|missing*) return 0 ;;
			esac
		done <<< "$out"
		return 1
		;;
	osarch)
		out=$(_lt_arch_installed 2>/dev/null) || return 1
		pkg=${out%% *}
		;;
	manjaro)
		pkg=linuxtoys-bin
		;;
	osappimage)
		_lt_appimage_install_damaged && return 0
		return 1
		;;
	*)
		return 1
		;;
	esac
	# pacman's -kk check reports missing files and directory permission
	# damage; a clean run is silent and exits 0. LC_ALL=C keeps the report
	# format parseable for the output check.
	out=$(LC_ALL=C pacman -Qkk "$pkg" 2>&1)
	rc=$?
	if [ "$rc" -ne 0 ]; then
		return 0
	fi
	if printf '%s\n' "$out" | grep -Eq 'missing|No such file|incorrect permission'; then
		return 0
	fi
	return 1
}

# The installed-state gate for the resolved route. Sets _lt_repair when the
# handlers must use repair/reinstall semantics, and terminates the run via
# info() when an intact installation is already at this release's version.
_lt_repair_gate () {
	local installed installed_kind cmp tag forced
	_lt_repair=""
	forced=0
	if [ "${LINUXTOYS_REINSTALL:-0}" = "1" ]; then
		forced=1
	fi
	installed=$(_lt_installed_version) || installed=""
	if [ -n "$installed" ]; then
		installed_kind="route"
	else
		# The route's package manager may not own this installation: an
		# AppImage launched on a native host is not a dpkg/rpm/pacman package.
		# A same-version integrated AppImage still means there is nothing for
		# this host's native route to install (and a blind native install
		# would collide with the package manager for no benefit).
		installed=$(_lt_appimage_version 2>/dev/null) || installed=""
		installed_kind="appimage"
	fi
	if [ -z "$installed" ]; then
		return 0
	fi
	tag=${_tag_name-}
	tag=${tag#v}
	cmp=$(_lt_version_cmp "$installed" "$tag") || return 0
	if [ "$cmp" -ne 0 ]; then
		# Older: the plain update path below. Newer: the legacy behavior —
		# the release asset would be a downgrade, which is the manager's
		# call, exactly as before this gate existed.
		return 0
	fi
	if [ "$installed_kind" = "appimage" ]; then
		if _lt_appimage_install_damaged; then
			_lt_warn "LinuxToys ${_tag_name} AppImage is installed but damaged (missing or altered launcher). Installing the native package to repair it..."
			return 0
		fi
		if [ "$forced" -eq 0 ]; then
			info "LinuxToys ${_tag_name} is already installed and up to date. Nothing to do (set LINUXTOYS_REINSTALL=1 to force a clean reinstall)."
		fi
		# A forced reinstall keeps the legacy behavior: the native handler
		# installs the package, which is the clean reinstall for this route.
		return 0
	fi
	if [ "$forced" -eq 0 ]; then
		if _lt_install_damaged; then
			_lt_warn "LinuxToys ${_tag_name} is installed but damaged (missing or altered files). Reinstalling to repair it..."
		else
			info "LinuxToys ${_tag_name} is already installed and up to date. Nothing to do (set LINUXTOYS_REINSTALL=1 to force a clean reinstall)."
		fi
	else
		_lt_note "Forcing a clean reinstall of LinuxToys ${_tag_name}..."
	fi
	_lt_repair=1
	return 0
}

# Delegate ISA policy to the application; the installer never keeps its own
# alias tables. Stage the release's own read-only validation code, gate the
# host, and payload-verify every downloaded release artifact.
architecture_prepare() {
    command -v python3 >/dev/null 2>&1 || error "Python 3 is required for safe architecture validation."
    _architecture_work=$(mktemp -d "${TMPDIR:-/tmp}/linuxtoys-preflight.XXXXXX") || error "Cannot stage preflight."
    trap 'rm -rf -- "${_architecture_work}"' EXIT
    _release_revision=""
    local source_dir revision file
    source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
    # Only a user-owned checkout may supply local executable validation code.
    # A downloaded installer in /tmp must not import an attacker's sibling p3/.
    if [ -e "$source_dir/.git" ] && [ -f "$source_dir/p3/app/architecture_cli.py" ] &&
       python3 - "$source_dir" <<'PYLOCAL'
import os, pathlib, stat, sys
root = pathlib.Path(sys.argv[1]).resolve()
paths = [root, root / 'p3', root / 'p3/app', root / 'p3/app/__init__.py']
paths += [root / 'p3/app' / name for name in (
    'architecture.py', 'architecture_cli.py', 'architecture_files.py', 'architecture_flatpak.py')]
for path in paths:
    metadata = path.lstat()
    if metadata.st_uid != os.getuid() or metadata.st_mode & 0o022 or stat.S_ISLNK(metadata.st_mode):
        raise SystemExit(1)
PYLOCAL
    then
        _architecture_cli="$source_dir/p3/app/architecture_cli.py"
    else
        revision=$(python3 -c 'import json,sys; from urllib.parse import quote; print(quote(json.load(sys.stdin)["tag_name"], safe=""))' <<< "$_api") || error "Release has no source tag."
        revision=$(curl -fsSL "https://api.github.com/repos/psygreg/linuxtoys/commits/$revision" 2>/dev/null | python3 -c 'import json,re,sys; s=json.load(sys.stdin)["sha"]; assert re.fullmatch("[0-9a-f]{40}",s); print(s)' 2>/dev/null) || revision=""
        if [ -z "$revision" ]; then
            # The release page still exposes the tag's commit when the API is
            # rate-limited or blocked, so keep the same immutable-pin flow.
            _lt_warn "GitHub API unavailable; resolving the release commit from its tag page..."
            _tag_path=$(python3 -c 'import sys; from urllib.parse import quote; print(quote(sys.argv[1], safe=""))' "$_tag_name") || _tag_path=""
            revision=$(
                curl -fsSL "https://github.com/psygreg/linuxtoys/releases/tag/$_tag_path" 2>/dev/null |
                    python3 -c 'import re,sys; m=re.search(r"/psygreg/linuxtoys/commit/([0-9a-f]{40})", sys.stdin.read()); print(m.group(1) if m else "")'
            ) || revision=""
        fi
        [ -n "$revision" ] || error "Cannot resolve immutable release source."
        _release_revision=$revision
        mkdir -p "$_architecture_work/app" || error "Cannot stage architecture helper."
        : > "$_architecture_work/app/__init__.py"
        for file in architecture.py architecture_files.py architecture_flatpak.py architecture_cli.py; do
            curl -fsSL "https://raw.githubusercontent.com/psygreg/linuxtoys/$revision/p3/app/$file" -o "$_architecture_work/app/$file" || error "Release lacks architecture validation; use a qualified release."
        done
        _architecture_cli="$_architecture_work/app/architecture_cli.py"
    fi
    python3 "$_architecture_cli" label host >/dev/null || error "Unsupported host architecture."
    printf '%s' "$_api" > "$_architecture_work/release.json"
}

architecture_verify() {
    python3 - "$_architecture_work/sha256sums.txt" "$1" <<'PYHASH' || error "Release checksum validation failed."
import hashlib, pathlib, sys
path = pathlib.Path(sys.argv[2])
records = [line.split() for line in pathlib.Path(sys.argv[1]).read_text().splitlines()]
expected = [row[0] for row in records if len(row) == 2 and row[1].lstrip("*") == path.name]
if len(expected) != 1:
    raise SystemExit("Missing or ambiguous release checksum")
digest = hashlib.sha256()
with path.open("rb") as source:
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
if digest.hexdigest() != expected[0]:
    raise SystemExit("Release checksum mismatch")
PYHASH
    _verify_refusal=$(python3 "$_architecture_cli" files "$1" 2>&1) ||
        error "${_verify_refusal:-Incompatible or unverified release payload.}"
}

osdeb() {
	if curl -fsSL "${_deb}" -o "/tmp/${_deb_name}"; then
		architecture_verify "/tmp/${_deb_name}"
		apt_transaction sudo apt update || true
		if apt_transaction sudo apt install -y ${_lt_repair:+"--reinstall"} "/tmp/${_deb_name}"; then
			info "LinuxToys installed or updated!"
		else
			error "Installation failed (apt)."
		fi
	else
		error "Failed to download: ${_deb_name}"
	fi
}

osrpm() {
	local _dnf_verb
	if curl -fsSL "${_rpm}" -o "/tmp/${_rpm_name}"; then
		architecture_verify "/tmp/${_rpm_name}"
		_dnf_verb=install
		if [ -n "${_lt_repair:-}" ]; then
			_dnf_verb=reinstall
		fi
		if command -v dnf >/dev/null 2>&1; then
			{ [ "$ID" = "rhel" ]; } && sudo subscription-manager repos --enable codeready-builder-for-rhel-$(rpm -E %rhel)-$(arch)-rpms && dnf_transaction sudo dnf install https://dl.fedoraproject.org/pub/epel/epel-release-latest-$(rpm -E %rhel).noarch.rpm
			{ [[ "$ID_LIKE" = *rhel* ]] && [ "$ID" != "rhel" ]; } && sudo dnf config-manager --set-enabled crb && dnf_transaction sudo dnf install epel-release
			if dnf_transaction sudo dnf "$_dnf_verb" -y "/tmp/${_rpm_name}"; then
				info "LinuxToys installed or updated!"
			else
				error "Installation failed (dnf)."
			fi
		else
			if dnf_transaction sudo yum "$_dnf_verb" -y "/tmp/${_rpm_name}"; then
				info "LinuxToys installed or updated!"
			else
				error "Installation failed (yum)."
			fi
		fi
	else
		error "Failed to download: ${_rpm_name}"
	fi
}

ossuse() {
    if curl -fsSL "${_rpm}" -o "/tmp/${_rpm_name}"; then
        architecture_verify "/tmp/${_rpm_name}"
        if sudo rpm -U --nodeps --replacefiles --replacepkgs "/tmp/${_rpm_name}"; then
            dependencies=(
                bash git curl wget python3 python3-gobject gtk3
                python3-requests python3-urllib3 python3-certifi util-linux polkit
                libvte-2_91-0 typelib-1_0-Vte-2.91 libappstream5 typelib-1_0-AppStream-1.0
                AppStream adwaita-icon-theme libzypp-plugin-appdata
            )
            for pkg in "${dependencies[@]}"; do
                zypper_transaction sudo zypper --non-interactive install "${pkg}"
            done
            info "LinuxToys installed or updated!"
        else
            error "Installation failed (rpm)."
        fi
    else
        error "Failed to download: ${_rpm_name}"
    fi
}

osarch() {
    [ -n "${_pkg:-}" ] || error "No Arch Linux package was found in the latest LinuxToys release."
    [ -n "${_pkg_name:-}" ] || error "Could not determine the LinuxToys Arch package filename."

    if pacman -Qi linuxtoys-bin &>/dev/null; then
        pacman_transaction sudo pacman -R --noconfirm linuxtoys-bin ||
            error "Failed to remove existing linuxtoys-bin package."
    fi

    if curl -fL --retry 3 "${_pkg}" -o "/tmp/${_pkg_name}"; then
        architecture_verify "/tmp/${_pkg_name}"
        if [ "$ID" = "cachyos" ]; then
            dependencies=(
                bash git curl wget appstream archlinux-appstream-data
                python python-gobject python-requests gtk3 vte3 sudo polkit util-linux
                webp-pixbuf-loader
            )
            for pkg in "${dependencies[@]}"; do
                pacman_transaction sudo pacman -S --noconfirm --needed "${pkg}"
            done
        fi
        if pacman_transaction sudo pacman -U --noconfirm "/tmp/${_pkg_name}"; then
            info "LinuxToys installed or updated!"
        else
            error "Installation failed (pacman)."
        fi
    else
        error "Failed to download: ${_pkg_name}"
    fi
}

osappimage() {
	local _appimage_dir _appimage_file _flatpak_scope _output

	[ -n "${_appimage:-}" ] || error "No AppImage was found in the latest LinuxToys release."
	[ -n "${_appimage_name:-}" ] || error "Could not determine the LinuxToys AppImage filename."

	# Make the integration stack ready before touching any existing LinuxToys
	# installation. A self-update from an eopkg install used to remove the
	# package first and then fail on these checks, leaving the host without a
	# working app. Solus does not ship Flatpak by default, so install it there
	# instead of refusing the update.
	if ! command -v flatpak >/dev/null 2>&1; then
		if command -v eopkg >/dev/null 2>&1; then
			printf "\e[0;36m[INFO]\e[m Installing Flatpak (required for the AppImage integration)...\n"
			if ! sudo eopkg it -y flatpak; then
				# A stale Solus repository index is a common first-install
				# failure; refresh it once and retry before giving up.
				sudo eopkg update-repo >/dev/null 2>&1 || true
				sudo eopkg it -y flatpak ||
					error "Failed to install Flatpak, which is required for the LinuxToys AppImage."
			fi
			command -v flatpak >/dev/null 2>&1 ||
				error "Flatpak was installed but is not available in PATH."
		else
			error "Flatpak is required to install the LinuxToys AppImage on this system."
		fi
	fi

	# Prefer the user's existing Flathub setup. If Flathub exists only system-wide,
	# use that scope instead, matching LinuxToys' normal Flatpak behavior.
	_flatpak_scope="--user"
	if flatpak remote-list --user --columns=name 2>/dev/null | grep -qx flathub; then
		:
	elif flatpak remote-list --system --columns=name 2>/dev/null | grep -qx flathub; then
		_flatpak_scope="--system"
	else
		flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo ||
			error "Failed to configure Flathub."
	fi

	if ! flatpak info "${_flatpak_scope}" it.mijorus.gearlever >/dev/null 2>&1; then
		if [ "${_flatpak_scope}" = "--system" ]; then
			sudo flatpak install --system -y flathub it.mijorus.gearlever ||
				error "Failed to install Gear Lever."
		else
			flatpak install --user -y flathub it.mijorus.gearlever ||
				error "Failed to install Gear Lever."
		fi
	fi

	_appimage_dir=$(mktemp -d "${TMPDIR:-/tmp}/linuxtoys-appimage.XXXXXX") ||
		error "Failed to create temporary AppImage directory."
	trap 'rm -rf -- "${_appimage_dir}"' EXIT
	_appimage_file="${_appimage_dir}/${_appimage_name}"

	printf "\e[0;36m[INFO]\e[m Downloading LinuxToys AppImage...\n"
	curl -fL --retry 3 "${_appimage}" -o "${_appimage_file}" ||
		error "Failed to download: ${_appimage_name}"
	architecture_verify "${_appimage_file}"
	chmod +x "${_appimage_file}" || error "Failed to make the AppImage executable."
	mkdir -p "${HOME}/AppImages" || error "Failed to create ${HOME}/AppImages."

	# Integrate the replacement BEFORE removing the existing installation so a
	# failed integration or launcher verification leaves the working AppImage
	# and its desktop entry untouched. The old files are removed only after the
	# new launcher is proven installed. The paths come from desktop entries as
	# well as ~/AppImages because Gear Lever's AppImage folder is a user
	# setting and a LinuxToys fallback integration is unknown to Gear Lever.
	local -a _previous_appimages=() _after_appimages=() _launcher_paths=()
	local -A _previous_seen=()
	local _previous_appimage _new_appimage _path_found
	while IFS= read -r _previous_appimage; do
		[ -n "$_previous_appimage" ] || continue
		[ -n "${_previous_seen[$_previous_appimage]:-}" ] && continue
		_previous_seen[$_previous_appimage]=1
		_previous_appimages+=("$_previous_appimage")
	done < <(_lt_appimage_installed_paths)

	printf "\e[0;36m[INFO]\e[m Integrating LinuxToys with Gear Lever...\n"
	# --yes skips Gear Lever's prompt (the piped "y" covers older CLI builds
	# without it); filter its benign GLib sandbox warnings the same way
	# packages.bash's _gearlever_filter_output does. _lt_host_exec keeps the
	# AppImage's bwrap wrapper off the host flatpak's PATH: on Solus, flatpak
	# resolves bwrap from PATH, and the wrapper's injected `--setenv PATH`
	# hides /app/bin in the sandbox ("bwrap: execvp gearlever: No such file
	# or directory").
	_output=$(printf 'y\n' | _lt_host_exec flatpak run it.mijorus.gearlever \
		--integrate --yes "${_appimage_file}" 2>&1) || {
		printf '%s\n' "${_output}" | grep -vE '^\*\* \([^)]+\): |^Gtk-Message: ' || true
		_lt_appimage_drop_unverified _previous_seen
		error "Failed to integrate LinuxToys AppImage with Gear Lever. The existing installation was left untouched."
	}
	printf '%s\n' "${_output}" |
		grep -vE '^\*\* \([^)]+\): |^Gtk-Message: ' || true

	mapfile -t _after_appimages < <(_lt_appimage_installed_paths)
	if [[ "$_output" == *"This AppImage is already integrated"* ]]; then
		# A repair or same-version run integrates byte-identical content.
		# Keep the matching installed copy (and its launcher) in place.
		_new_appimage=""
		for _previous_appimage in "${_after_appimages[@]}"; do
			if cmp -s -- "${_appimage_file}" "$_previous_appimage"; then
				_new_appimage="$_previous_appimage"
				break
			fi
		done
		[ -n "$_new_appimage" ] ||
			error "Gear Lever reported the AppImage as already integrated, but no matching LinuxToys installation was found."
	else
		# Gear Lever prints the final destination path. It moves or copies
		# the file into its configured AppImage folder, so the temporary
		# input path is not what the launcher points at.
		_new_appimage=$(printf '%s\n' "${_output}" |
			sed -n 's/ was integrated successfully$//p' | tail -n1)
		if [ -z "$_new_appimage" ]; then
			# Older Gear Lever builds omit the confirmation line: the new
			# launcher is the only installed path that was not there before.
			for _previous_appimage in "${_after_appimages[@]}"; do
				[ -n "${_previous_seen[$_previous_appimage]:-}" ] && continue
				_new_appimage="$_previous_appimage"
				break
			done
		fi
		if [ -z "$_new_appimage" ] || [ ! -f "$_new_appimage" ] || [ ! -x "$_new_appimage" ]; then
			_lt_appimage_drop_unverified _previous_seen
			error "Gear Lever did not produce a working LinuxToys launcher. The existing installation was left untouched."
		fi
	fi

	# A desktop entry referencing the new file is what proves the integration
	# actually produced the menu launcher Gear Lever reported. Check launcher
	# paths, not the installed file list: the latter also contains files in
	# ~/AppImages that no desktop entry points at yet.
	mapfile -t _launcher_paths < <(_lt_appimage_paths)
	if [ -n "$_new_appimage" ]; then
		_path_found=0
		for _previous_appimage in "${_launcher_paths[@]}"; do
			[ "$_previous_appimage" = "$_new_appimage" ] && _path_found=1
		done
		if [ "$_path_found" -eq 0 ]; then
			_lt_appimage_drop_unverified _previous_seen
			error "Gear Lever integrated an AppImage but no LinuxToys launcher references it. The existing installation was left untouched."
		fi
	fi

	# Remove the previous AppImages only now that the new launcher is verified.
	# A removal failure never turns a working update into a failed one: it only
	# leaves an extra launcher that a later run can clear.
	for _previous_appimage in "${_previous_appimages[@]}"; do
		[ -n "$_new_appimage" ] && [ "$_previous_appimage" = "$_new_appimage" ] && continue
		printf "\e[0;36m[INFO]\e[m Removing previous LinuxToys AppImage: %s...\n" "${_previous_appimage}"
		# Absolute path: Gear Lever's CLI matches the file argument by exact
		# string equality against the integrated desktop entry's path. A
		# fallback-integrated AppImage is not known to Gear Lever and prints
		# "not integrated"; that is not a failure, the direct removal below is
		# the normal path for it.
		_output=$(printf 'y\n' | _lt_host_exec flatpak run it.mijorus.gearlever \
			--remove --yes "$_previous_appimage" 2>&1) || true
		printf '%s\n' "${_output}" | grep -vE \
			'^\*\* \([^)]+\): |^Gtk-Message: |^This AppImage is not integrated$|^Error: AppImage not integrated$' || true

		if [ -e "$_previous_appimage" ] || [ -L "$_previous_appimage" ]; then
			rm -f -- "$_previous_appimage" ||
				_lt_warn "Failed to remove previous LinuxToys AppImage: ${_previous_appimage}"
		fi
		_lt_appimage_cleanup_artifacts "$_previous_appimage" ||
			_lt_warn "Failed to remove launch artifacts for: ${_previous_appimage}"
	done

	# Only remove the native installation after the replacement is verified
	# and integrated. A failed download or integration must leave the working
	# package in place.
	if command -v rpm-ostree >/dev/null 2>&1 && [ -f /run/ostree-booted ] &&
		rpm -qi linuxtoys >/dev/null 2>&1; then
		printf "\e[0;36m[INFO]\e[m Removing existing rpm-ostree layered LinuxToys...\n"
		sudo rpm-ostree remove linuxtoys ||
			printf "\e[0;33m[WARN]\e[m Failed to remove the layered LinuxToys package; its desktop entry may keep appearing alongside the AppImage.\n"
	fi

	# Solus native packages can leave a conflicting desktop entry behind when
	# the AppImage is integrated; the old entry is removed with the package.
	if [ "${ID:-}" = "solus" ] && command -v eopkg >/dev/null 2>&1 &&
		eopkg list-installed linuxtoys >/dev/null 2>&1; then
		printf "\e[0;36m[INFO]\e[m Removing existing eopkg LinuxToys installation...\n"
		sudo eopkg remove -y linuxtoys ||
			_lt_warn "Failed to remove the existing eopkg LinuxToys installation; its desktop entry may keep appearing alongside the AppImage."
	fi

	info "LinuxToys installed or updated!"
}

manjaro() {
    if [ -n "${_lt_repair:-}" ]; then
        # pamac skips the build of an up-to-date package, so a same-version
        # repair must remove the damaged package first; the AUR build then
        # installs a fresh copy.
        if pacman -Qi linuxtoys-bin &>/dev/null; then
            pacman_transaction sudo pacman -R --noconfirm linuxtoys-bin ||
                error "Failed to remove the damaged linuxtoys-bin package."
        fi
    fi
    # --no-confirm is mandatory here: the self-updater runs this handler with no
    # usable stdin, so pamac's "Apply transaction ? [e/s/N]" prompt would read
    # EOF and default to N, cancelling the update.
    { pacman_transaction sudo pamac build --no-confirm linuxtoys-bin && info "LinuxToys installed or updated!"; } || error "Failed to build linuxtoys-bin from the AUR."
}

# NixOS and its derivatives do not manage packages through the distro package
# managers the handlers above drive. The project's flake is the supported
# installation method there: the package goes into the user's Nix profile,
# while the system generation stays the user's declarative responsibility.
# Releases made before the flake existed are handled by retrying from the
# default branch, which carries it.
osnix() {
    command -v nix >/dev/null 2>&1 ||
        error "Nix is required to install LinuxToys on NixOS."

    local _ref _tag=""
    _ref="github:psygreg/linuxtoys#linuxtoys"

    # Prefer the same release install.sh would install elsewhere. Without
    # curl (or a usable release API) the default branch still has the flake.
    if command -v curl >/dev/null 2>&1; then
        _tag=$(curl -fsSL "https://api.github.com/repos/psygreg/linuxtoys/releases/latest" 2>/dev/null |
            grep -Pio '"tag_name":\s*"\K[^"]+' | head -n 1 || true)
    fi
    if [ -n "$_tag" ]; then
        _ref="github:psygreg/linuxtoys/${_tag}#linuxtoys"
    fi

    if [ "${LINUXTOYS_REINSTALL:-0}" = "1" ]; then
        _lt_note "Removing the existing LinuxToys Nix profile entry..."
        nix --extra-experimental-features "nix-command flakes" \
            profile remove linuxtoys >/dev/null 2>&1 || true
    fi

    _lt_note "Installing LinuxToys from the upstream Nix flake..."
    if ! nix --extra-experimental-features "nix-command flakes" \
        profile install "$_ref"; then
        if [ -n "$_tag" ]; then
            _lt_warn "Could not install release ${_tag}; trying the default branch (it carries the flake)."
            _ref="github:psygreg/linuxtoys#linuxtoys"
            nix --extra-experimental-features "nix-command flakes" \
                profile install "$_ref" || error "Failed to install LinuxToys with Nix."
        else
            error "Failed to install LinuxToys with Nix."
        fi
    fi

    # `nix profile install` is a no-op when the flake is already present, so
    # ask for an explicit upgrade as well. It is harmless on a fresh install.
    nix --extra-experimental-features "nix-command flakes" \
        profile upgrade linuxtoys >/dev/null 2>&1 || true

    # A user profile's share/ directory is not part of every desktop session's
    # XDG_DATA_DIRS (NixOS user profiles are the common case), so mirror the
    # package's desktop entry and icon into the user's local data directories.
    # Exec points at the stable profile symlink, so upgrades do not leave a
    # dangling store path behind.
    local _profile="${NIX_PROFILE:-$HOME/.nix-profile}"
    local _desktop="$_profile/share/applications/toys.linux.LinuxToys.desktop"
    local _apps="$HOME/.local/share/applications"
    if [ -f "$_desktop" ]; then
        mkdir -p "$_apps" "$HOME/.local/share/icons/hicolor/scalable/apps"
        sed "s|^Exec=.*|Exec=$_profile/bin/linuxtoys --gui %U|" \
            "$_desktop" > "$_apps/toys.linux.LinuxToys.desktop"
        chmod 644 "$_apps/toys.linux.LinuxToys.desktop"
        if [ -f "$_profile/share/icons/hicolor/scalable/apps/linuxtoys.svg" ]; then
            cp "$_profile/share/icons/hicolor/scalable/apps/linuxtoys.svg" \
                "$HOME/.local/share/icons/hicolor/scalable/apps/linuxtoys.svg"
            chmod 644 "$HOME/.local/share/icons/hicolor/scalable/apps/linuxtoys.svg"
        fi
        command -v update-desktop-database >/dev/null 2>&1 &&
            update-desktop-database "$_apps" >/dev/null 2>&1 || true
    fi

    info "LinuxToys installed or updated!"
}

requires_appimage() {
    # rpm-ostree immutable systems use the AppImage route as well: the native
    # package would have to be layered with rpm-ostree, which the AppImage
    # (via Gear Lever) avoids entirely. Mirrors the app's ostree/ublue keys.
    if command -v rpm-ostree >/dev/null 2>&1 && [ -f /run/ostree-booted ]; then
        return 0
    fi
    local distro_id="${ID,,}" distro_like=" ${ID_LIKE,,} "
    local distro_variant="${VARIANT_ID,,} ${VARIANT,,} ${NAME,,} ${PRETTY_NAME,,}"

    case "$distro_id" in
        steamos|gnomeos|kde-linux|dakota|bluefin-dakota) return 0 ;;
        bluefin)
            [[ "$distro_variant" == *dakota* || "$distro_like" == *" gnomeos "* ]] && return 0
            ;;
    esac
    [[ "$distro_like" == *" gnomeos "* ]]
}

# Resolve the installation route for this host: which handler runs and which
# release-asset kind that handler consumes (empty when the handler needs no
# package asset at all — the Manjaro-family AUR build). $ID wins; $ID_LIKE is
# only the fallback when no known ID matches, mirroring os-release semantics.
# Immutable hosts and Solus always take the AppImage route.
_resolve_route() {
    # NixOS manages packages declaratively, not through pacman/apt/dnf/zypper;
    # its supported route is the project's flake. A Nix installation on any
    # other host is a side installation and keeps that host's native route.
    local _id_like="${ID_LIKE:-}"
    if [ "${ID:-}" = nixos ] || [[ " ${_id_like,,} " == *" nixos "* ]]; then
        _route_handler=osnix
        _route_kind=""
        return 0
    fi
    if requires_appimage || [ "${ID:-}" = solus ]; then
        _route_handler=osappimage
        _route_kind=appimage
        return 0
    fi
    case "${ID:-}" in
        debian|ubuntu|deepin) _route_handler=osdeb; _route_kind=deb ;;
        fedora|rhel|centos|rocky|almalinux) _route_handler=osrpm; _route_kind=rpm ;;
        suse|opensuse) _route_handler=ossuse; _route_kind=rpm ;;
        manjaro|biglinux|bigcommunity) _route_handler=manjaro; _route_kind="" ;;
        steamos) _route_handler=osappimage; _route_kind=appimage ;;
        arch|cachyos|artix) _route_handler=osarch; _route_kind=arch ;;
        *)
            case "${ID_LIKE:-}" in
                *debian*|*ubuntu*) _route_handler=osdeb; _route_kind=deb ;;
                *rhel*|*fedora*) _route_handler=osrpm; _route_kind=rpm ;;
                *manjaro*) _route_handler=manjaro; _route_kind="" ;;
                *suse*) _route_handler=ossuse; _route_kind=rpm ;;
                *arch*) _route_handler=osarch; _route_kind=arch ;;
                *) return 1 ;;
            esac
            ;;
    esac
}

# Resolve the latest stable release from GitHub's public pages when the REST
# API is unavailable (rate limit, blocked API host, ...). Prints the same
# release shape the installer consumes: tag_name plus assets[] name and URL.
_lt_fetch_latest_release_web() {
	python3 - <<'PYREL'
import html
import json
import re
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

HEADERS = {"User-Agent": "LinuxToys Installer", "Accept": "text/html"}
BASE = "https://github.com/psygreg/linuxtoys"


def fetch(url):
    with urlopen(Request(url, headers=HEADERS), timeout=20) as response:
        return response.read(8 * 1024 * 1024 + 1), response.geturl()


try:
    data, final_url = fetch(BASE + "/releases/latest")
    parts = urlsplit(final_url)
    marker = "/releases/tag/"
    if marker not in parts.path:
        raise SystemExit("no release tag in " + final_url)
    tag_path = parts.path.split(marker, 1)[1]
    tag = unquote(tag_path).strip("/")
    assets_path = (
        parts.path.split(marker, 1)[0]
        + "/releases/expanded_assets/"
        + tag_path
    )
    assets_url = urlunsplit((parts.scheme, parts.netloc, assets_path, "", ""))
    data, _ = fetch(assets_url)
    if len(data) > 8 * 1024 * 1024:
        raise SystemExit("release assets page exceeds size limit")
    page = data.decode("utf-8", "replace")
    assets = []
    seen = set()
    for raw in re.findall(r'href="([^"]+)"', page):
        href = html.unescape(raw)
        if "/releases/download/" not in href:
            continue
        url = urljoin("https://github.com/", href)
        parsed = urlsplit(url)
        if parsed.scheme != "https":
            continue
        if "/psygreg/linuxtoys/releases/download/" not in parsed.path:
            continue
        name = unquote(parsed.path.rsplit("/", 1)[-1]).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        assets.append({"name": name, "browser_download_url": url})
    if not assets:
        raise SystemExit("release page lists no assets")
    print(json.dumps({"tag_name": tag, "body": "", "assets": assets}))
except SystemExit:
    raise
except Exception as exc:
    raise SystemExit(str(exc))
PYREL
}

installer() {
	if [ -r /etc/os-release ]; then
		. /etc/os-release
	else
		error "Unsupported operating system (no /etc/os-release)."
	fi

	# Resolve the route first: the NixOS route consumes no release asset and
	# must not depend on the Python/curl release staging below (a minimal
	# NixOS host has neither guaranteed).
	_route_handler="" _route_kind=""
	_resolve_route || error "Unsupported operating system."
	_lt_repair=""

	if [ "$_route_handler" = "osnix" ]; then
		osnix
		return 0
	fi

	printf "\e[0;36m[INFO]\e[m Fetching latest release from GitHub...\n"
	_api=$(curl -fsSL "https://api.github.com/repos/psygreg/linuxtoys/releases/latest" 2>/dev/null)

	if [ -z "${_api}" ]; then
		printf "\e[0;33m[WARN]\e[m GitHub API unavailable, trying the GitHub release page...\n"
		_api=$(_lt_fetch_latest_release_web 2>/dev/null) || _api=""
	fi

	if [ -z "${_api}" ]; then
		error "Failed to fetch release information from GitHub"
	fi

	_tag_name=$(echo "${_api}" | grep -Pio '"tag_name":\s*"\K[^"]+')

	if [ -z "${_tag_name}" ]; then
		# A proxy or captive portal can answer the API with a 200 page that
		# carries no release JSON; fall back to the public release page too.
		printf "\e[0;33m[WARN]\e[m GitHub API response was unusable, trying the GitHub release page...\n"
		_api=$(_lt_fetch_latest_release_web 2>/dev/null) || _api=""
		_tag_name=$(echo "${_api}" | grep -Pio '"tag_name":\s*"\K[^"]+')
	fi

	if [ -z "${_tag_name}" ]; then
		error "Failed to fetch release information from GitHub"
	fi

	# An installation already at this release's version is verified and
	# repaired instead of blind-reinstalled (a same-version reinstall would
	# silently keep any damage), and an intact one needs neither the
	# architecture staging nor any download at all.
	_lt_repair_gate

	# Stage the release's own architecture validation, verify the host, and
	# select exactly one verified native release asset with its checksum
	# manifest (no positional/foreign fallback).
	architecture_prepare
	# Put the app's polkit-first privilege dispatcher in place before any
	# handler runs. The release-pinned client is only fetched when this shell
	# did not inherit the app core's own sudo function.
	_lti_priv_prepare
	_checksum_url=$(python3 -c 'import json,sys; a=[x["browser_download_url"] for x in json.load(sys.stdin).get("assets",[]) if x.get("name")=="sha256sums.txt"]; assert len(a)==1 and a[0].startswith("https://"); print(a[0])' <<< "$_api") || error "Release has no unique checksum manifest."
	curl -fsSL "$_checksum_url" -o "$_architecture_work/sha256sums.txt" || error "Cannot download release checksums."

	# Select only the release asset that route consumes. The staged ISA
	# policy (architecture_prepare/verify) refuses foreign or unreviewed
	# payloads, so a host whose architecture has no native package of its
	# kind in the release — an aarch64 host on an x86-only release — has no
	# candidate at all here.
	local selected _kind_label
	if [ -n "${_route_kind}" ]; then
		if selected=$(python3 "$_architecture_cli" release --kind "${_route_kind}" "$_architecture_work/release.json"); then
			case "${_route_kind}" in
				deb) _deb="$selected"; _deb_name=$(basename "$_deb") ;;
				rpm) _rpm="$selected"; _rpm_name=$(basename "$_rpm") ;;
				arch) _pkg="$selected"; _pkg_name=$(basename "$_pkg") ;;
				appimage) _appimage="$selected"; _appimage_name=$(basename "$_appimage") ;;
			esac
		# Availability fallback: the AppImage route itself has nothing to fall
		# back to, but a native-package route may still find a verified native
		# AppImage for this host. Route through Gear Lever instead of failing
		# closed; the notice is the only thing separating this path from an
		# immutable-host installation.
		elif [ "${_route_kind}" != "appimage" ] &&
			_appimage=$(python3 "$_architecture_cli" release --kind appimage "$_architecture_work/release.json"); then
			_appimage_name=$(basename "$_appimage")
			case "${_route_kind}" in
				deb) _kind_label="Debian" ;;
				rpm) _kind_label="RPM" ;;
				arch) _kind_label="Arch Linux" ;;
			esac
			if [ -n "${_lt_repair:-}" ]; then
				# An AppImage cannot restore the native installation's files;
				# repairing through it would add a second install instead.
				error "Cannot repair the native LinuxToys installation: this release has no ${_kind_label} package for this architecture."
			fi
			_lt_warn "No native ${_kind_label} package for this architecture was found in the latest release. Falling back to the AppImage installation."
			osappimage
			return
		else
			error "No unique verified native LinuxToys release asset."
		fi
	fi

	"$_route_handler"
}

if [ -t 0 ] && [ "${LINUXTOYS_NONINTERACTIVE:-0}" != "1" ]; then
    header
    printf 'Do you wish to install or update LinuxToys? (y/n): '
    read -r _answer < /dev/tty
    if [ "${_answer}" != "y" ]; then info "Installation aborted."; fi
    installer
else
    header
    installer
fi

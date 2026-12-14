# LONGTERM

<!-- Project long-term memory read by agent-reflex. Facts are appended automatically and can be edited by hand. -->

## 2026-12-02 17:59 — session ses_dc82
- The shell guardrail blocks scripts that shadow `pkg_install`/`jq` with stub functions.

## 2026-12-02 18:02 — session ses_dc82
- `pkg_install` is a feature-install helper, which is why the log showed `Packages jq already installed, skipping.` during a pure system update.

## 2026-12-02 18:28 — session ses_dc82
- The simulated `Remv` lines are ignored by the architecture check; all planned `Inst` packages still have their architectures validated, so foreign-ISA refusals are unchanged.
- The preflight simulates with `--no-remove`, but the real install (`apt-get install -y`) allows apt to replace the old driver packages.

## 2026-12-03 23:42 — session ses_dc1c
- - **Valid installation** (`oh-my-zsh.sh` present): updates it in place with the upstream `tools/upgrade.sh` when Git metadata is available, repairs `~/.zshrc`, changes the login shell, and reports success instead of dying.

## 2026-12-04 00:05 — session ses_dc1c
- - **Dependencies**: `git` is installed alongside `zsh` since the upstream installer and updater require it.
- Already-configured files are left untouched; an existing `.zshrc.bak` is preserved with a timestamp instead of being clobbered.
- Do not claim success solely from a textual match.
- - It also matches a loader inside an uncalled function or a false conditional, and misses a multi-line `source \` continuation (the old simple grep would have matched the second line), so the new detection is more accurate overall but not complete.
- - A regular file at `$OMZ_DIR` bypasses `omz_dir_is_repairable` entirely because line 149 checks only `-d`; it is moved at 159.

## 2026-12-04 03:30 — session ses_dc10
- - Hidden on **gregOS** (`!gregos`), plus `!steamos` and `!cachy` because those platforms require their own signed-kernel flows.

## 2026-12-04 05:36 — session ses_dc08
- Considering AMD's installer is not open source, I've decided to just make the script no longer available for Zorin.

## 2026-12-04 11:53 — session ses_dbfa
- - Standard search: all three filter groups.
- - The TUI keeps its terminal-friendly `▾` control because it cannot load GTK icon themes.

## 2026-12-04 12:16 — session ses_dbfa
- - GUI: `_clear_search_results()` resets Category, Source, and Installation back to their “All” states before returning to the previous view.
- Root cause: GTK computes `GtkEntry`’s natural width from `max-width-chars` when that property is set, and the header layout also needed an explicit resize request after each text change.
- Root cause: GTK3’s `GtkEntry` natural width follows `max-width-chars` whenever that property is set.

## 2026-12-04 12:32 — session ses_dbfa
- Root cause of the warnings: `GtkEditable`’s `insert-text`/`delete-text` signals trigger a known PyGObject marshalling bug (`g_value_get_int` assertion) when connected from Python.

## 2026-12-04 13:15 — session ses_dbed
- The primary cause is repeated filesystem/PATH probes.
- The profile pinpoints it: `installed_source()` probes `which("nix")` / `which("brew")` tens of thousands of times per refresh.

## 2026-12-04 13:33 — session ses_dbed
- The executable cache needs invalidation on the post-install checks in the URI, MCP, and manifest bootstrap flows, otherwise a fresh install could be missed.

## 2026-12-04 23:15 — session ses_dbcc
- - **Unchecked failures** — `curl | bash` masked download failures, and `wget`/`tar`/installer errors did not stop the script, so it could still report success and open the WebUI.
- - Resolves the actual amd64/x86_64 `.tar.gz` asset URL from the GitHub release API.

## 2026-12-05 03:14 — session ses_dbbd
- - tag_name is nonempty (expected 7.13.x or newer)

## 2026-12-05 22:29 — session ses_db7d
- The fingerprint enrolling process should only error out and cause auto-reversion if the fingerprint scanning device isn't compatible with fprintd, otherwise, exit with 100 (cancelled).

## 2026-12-06 00:00 — session ses_db77
- Skips with a warning when the secrets are absent, and never runs in test mode.
- Refuses downgrades and wrong-package clones, no-ops when the AUR already has that version/hash, and supports `--dry-run` plus `AUR_GIT_URL` overrides for local testing.
- Dependency/build-function changes therefore propagate automatically.

## 2026-12-06 06:16 — session ses_db61
- X is the major version, taken from the version currently stored in src/ver (7 at the time of writing).
- if a script, repository listing or package overlay relies on functions that were changed or created from the bash libraries in that period, make them hidden so the user can't run scripts that rely on features or corrections their app doesn't yet have
- YYYY.MMDD is the current date in UTC, so maintainers in different time zones always generate the same version.

## 2026-12-06 15:27 — session ses_db44
- Once public, edits don't erase issue history.
- Server logs and 422 responses include raw input. jsonable_encoder(errors) includes input, so up to 512 KB of unredacted user text lands in your logs and is echoed back.
- App tokens are server-signed, bound to the install hash, carry issue/expiry times and key version, and expire server-side.
- Embed a timestamp and key version in the HMAC'd body.
- Bind to localhost, and only honor proxy headers from the proxy (e.g. uvicorn --forwarded-allow-ips).
- Lower priority App tokens never expire server-side (BOOTSTRAP_EXPIRY_DAYS only governs the client cache), and the only way to revoke is rotating TOKEN_SECRET, which invalidates everyone.

## 2026-12-06 21:22 — session ses_db2d
- **`p3/libs/nixsys.bash`**: added `_nix_ensure_daemon_running`, called from `_nix_ensure_daemon_access`, so existing installations and every Nix entry point repair a disabled daemon before running Nix.

## 2026-12-07 15:22 — session ses_daef
- Debian's contrib steam-installer unconditionally Depends: steam-libs-i386 (= 1:1.0.0.83~ds-3), an i386-architecture package; on x86_64 hosts without dpkg's i386 foreign architecture the apt plan can never resolve. Cure: dpkg --add-architecture i386 + apt-get update — no Valve repo entry is needed (contrib's steam-libs/steam-libs-i386 ship in Debian's own archive once i386 is readable); repos.json's Steam overlay only adds the steam-devices native dep.

## 2026-12-14 10:50 — session ses_d8be
- The CachyOS mirror preflight (`_linuxtoys_prepare_session` in `p3/libs/linuxtoys.bash`) refreshes pacman databases through `_cachyos_sync_databases`, which loads `p3/libs/packages.bash` on demand (the preamble also serves raw-manager scripts without PACKAGE_OPS) and calls `pacman_transaction`, so a live db.lck holder is waited out and lock refusals are retried instead of aborting the mirror refresh; the bare `sudo_ pacman -Sy` is only the fallback when the library is unavailable.

## 2026-12-14 10:50 — session ses_d8be
- pacman 7 reports the db.lck refusal for a database sync as "failed to synchronize all databases (unable to lock database)" (pt_BR: "não foi possível travar a base de dados"), which `_pkg_lock_refused pacman` matches; the "failed to init transaction" wording belongs to full transactions.

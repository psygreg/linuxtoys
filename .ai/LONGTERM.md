# LONGTERM

<!-- Project long-term memory read by agent-reflex. Facts are appended automatically and can be edited by hand. -->

## 2026-12-02 17:48 — session ses_dc82
- For a detailed map of modules, functions, and application structure, please refer to [ARCHITECTURE.md](ARCHITECTURE.md).
- It all proceeded as expected, but it seems to have attempted to install jq which a system update shouldn't do, as it's meant to update the system, not install features.
- This document outlines the mandatory rules and workflow for all AI agents working within this repository.
- # instead of failing with "command not found" partway through.
- # First 1KB of /run/media/hdd1/dev/github/linuxtoys/p3/scripts/sysup.sh (file too large to show full content, and no outline available)
- >>> Curl error (56): Failure when receiving data from the peer for https://mirrors.fedoraproject.org/metalink?repo=updates-released-f45&arch=x86_64 [Recv failure: Connection reset by peer] - https://mirrors.fedoraproject.org/metalink?repo=updates-released-f45&arch=x86_64
- Custom steps should be employed if needed on top of the core libraries functions to ensure installed features can be later removed cleanly.

## 2026-12-02 17:59 — session ses_dc82
- # sysup is also launched directly by the headless updater service.
- Since the fix removes those calls entirely, I'll assert their absence instead of stubbing them.
- The shell guardrail blocks scripts that shadow `pkg_install`/`jq` with stub functions.

## 2026-12-02 18:02 — session ses_dc82
- I'll remove that dependency and parse the simple version fields with the tools already used in that pipeline.
- - Confirmed no call to `pkg_install` or `jq` remains in the function.
- The culprit is line 108: `release_upgrade()` calls `pkg_install jq` just to parse `releases.json`.
- - `bash -n p3/scripts/sysup.sh` passes; `shellcheck` reports only the pre-existing i18n variable warnings.
- `pkg_install` is a feature-install helper, which is why the log showed `Packages jq already installed, skipping.` during a pure system update.

## 2026-12-02 18:08 — session ses_dc82
- Architecture preflight refused: apt cannot plan the install of nvidia-driver-620-open: E: Packages need to be removed but remove is disabled.
- The old `cd $HOME; sudo rm -rf davincibox` never removed the cached clone and could have deleted an unrelated `~/davincibox`.
- `check_disk_space` didn't catch it because it checks `$HOME` and `/var` (the real disk), not the tmpfs directory the download actually used.
- - `dv_atom_in` now calls `prep_tmp_noram` before cloning, so the download/extraction happens in `$HOME/.cache/linuxtoys/tmp` — the same filesystem `check_disk_space` validates.
- `bash -n` passes, and shellcheck only reports pre-existing warnings.
- The bug was only in the local OSTree installer.
- Another bug, this time with Nvidia driver installation and architecture preflight:

## 2026-12-02 18:22 — session ses_dc82
- - Confirmed no call to `pkg_install` or `jq` remains in the function.
- fedora_version=$(curl -fsSL https://fedoraproject.org/releases.json 2>/dev/null |
- - `bash -n p3/scripts/sysup.sh` passes; `shellcheck` reports only the pre-existing i18n variable warnings.

## 2026-12-02 18:28 — session ses_dc82
- The simulated `Remv` lines are ignored by the architecture check; all planned `Inst` packages still have their architectures validated, so foreign-ISA refusals are unchanged.
- `--no-remove` makes apt abort whenever the plan needs to remove anything:
- The change is staged but not committed; `.ai/LONGTERM.md` was modified by the memory system and left unstaged.
- Removed `--no-remove` from the simulation so it mirrors the actual install command, and documented why.
- A bug was reported with the nix subsystem:
- The preflight simulates with `--no-remove`, but the real install (`apt-get install -y`) allows apt to replace the old driver packages.
- Pending operations were kept.

## 2026-12-02 18:49 — session ses_dc82
- `p3/libs/nixsys.bash` and `.ai/ARCHITECTURE.md` are staged but not committed.
- If neither an existing channel nor a registry nixpkgs can be found, the rebuild now stops early with an actionable message instead of Home Manager's confusing traceback.
- at /nix/store/4dj7q6qzx7gfwr24j9pwj0mm25ifky12-home-manager-source/modules/default.nix:60:5:
- `py_compile` and `git diff --check` pass.
- With no nixpkgs channel and no `nixpkgs` entry in `NIX_PATH`, that import fails exactly as logged:

## 2026-12-02 18:52 — session ses_dc82
- The warning is emitted only when the Python helper **actually ran and failed** — a missing `git`/`jq`/`python3` returns silently before that.
- Flake-based Home Manager configurations were unaffected; only the classic `-f` path was.
- The nixpkgs error is the already-fixed #1619 issue; this report is from 7.12.10, which predates that commit.

## 2026-12-03 16:52 — session ses_dc38
- Please investigate and patch the cause of this problem.
- Let me verify the key detail about the install route before patching.
- I'll investigate the architecture preflight logic and how it checks package availability.
- I've checked and the 'extra' repository should offer f3.
- Scripts executed: 1/1 | OS: biglinux | linuxtoys 7.12.11 | Interface: GUI | Init: systemd | CPU: Intel(R) Core(TM) i5-10210U CPU @ 1.60GHz | RAM: 11.5 GiB | GPU: Intel Corporation CometLake-U GT2 [UHD Graphics] (rev 02) | Desktop: KDE | Compositor: KWin (Wayland) | Recent scripts: F3 (Fight Flash Fraud) → Atualizar Sistema

## 2026-12-03 22:55 — session ses_dc1e
- The files for the remote scripts used in
- Another bug reported, this time on Linux Mint.
- # dependencies -- compile python2
- { is_rocm_capable && pkg_install rocm-comgr rocm-runtime rccl rocalution rocblas rocfft rocm-smi rocsolver rocsparse rocm-device-libs rocminfo rocm-hip hiprand rocm-opencl clinfo && sudo usermod -aG render,video "$USER"; } || true
- # Rusticl must be installed in the container, not only on its host.
- move_ /opt/resolve/libs/libgmodule* /opt/resolve/libs/disabled/
- The old 'cd $HOME; rm -rf davincibox' never
- Scripts executed: 1/1 | OS: linuxmint 22.3 (Zena) | linuxtoys 7.12.11 | Interface: GUI | Init: systemd | CPU: 12th Gen Intel(R) Core(TM) i5-12450H | RAM: 7.5 GiB | GPU 1: NVIDIA Corporation GA107 [GeForce RTX 2050] (rev a1) | GPU 2: Intel Corporation Alder Lake-P GT1 [UHD Graphics] (rev 0c) | Desktop: X-Cinnamon | Compositor: Muffin

## 2026-12-03 23:40 — session ses_dc1b
- I'll make it return so the assertions can inspect the recorded command line.
- `.ai/ARCHITECTURE.md` was updated to document the non-interactive pamac build.
- [e/s/N]"*, chose the default **N**, and cancelled the transaction.
- There seems to be a potential issue installing/updating the package from the AUR:
- - transaction failure still produces the AUR error
- Both files are staged, not committed, per the repo policy.
- Reflecting the internal changes of the app to operate with polkit first, and only do the custom password prompts with sudo as a fallback, I'd like to revise the install/update script to follow that preference.
- We need to bypass this user input request making it immediately install/update.

## 2026-12-03 23:42 — session ses_dc1c
- - All changes must remain **uncommitted** in the working directory.
- Do not submit code without demonstrable proof of correctness via tests.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- `textual` and `pyte` are vendored in, so any features for the TUI should be compatible with the version shipped with the app.
- Use type hinting extensively.
- Agents must adhere to standard best practices for the languages used:
- - **Valid installation** (`oh-my-zsh.sh` present): updates it in place with the upstream `tools/upgrade.sh` when Git metadata is available, repairs `~/.zshrc`, changes the login shell, and reports success instead of dying.

## 2026-12-04 00:05 — session ses_dc1c
- - **Dependencies**: `git` is installed alongside `zsh` since the upstream installer and updater require it.
- - A behavioral harness covering valid/empty, custom, already-configured, broken, fresh, custom fresh, installer-failure, `ZDOTDIR`, unrelated-directory, and ancestor-path cases is at `/tmp/opencode/test_ohmyz_repair.sh`.
- Already-configured files are left untouched; an existing `.zshrc.bak` is preserved with a timestamp instead of being clobbered.
- ### Other remaining issues
- | 8 | **Resolved.** `pkg_install zsh git` at 44 and post-install `-s`/`-d` check at 175.
- - **Path safety**: `ZSH`/`ZDOTDIR` are absolutized, and paths equal to `/`, `$HOME`, ancestors of `$HOME`, containing relative components, or placing `.zshrc` inside `$ZSH` are rejected.
- Do not claim success solely from a textual match.
- - It also matches a loader inside an uncalled function or a false conditional, and misses a multi-line `source \` continuation (the old simple grep would have matched the second line), so the new detection is more accurate overall but not complete.
- - A regular file at `$OMZ_DIR` bypasses `omz_dir_is_repairable` entirely because line 149 checks only `-d`; it is moved at 159.

## 2026-12-04 01:08 — session ses_dc17
- - All changes must remain **uncommitted** in the working directory.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- - The final link step for the lib test binary (`_catalog_rs-<hash>`) failed because the PyO3 (0.24.2) symbols are unresolved — the Python shared library is not being linked into the test harness.
- We need to rework the flatpak catalog system to fetch and display apps from all available repositories, linking them correctly on the app page headers, using a specialized icon when available like flathub, verified flathub and flatpark, otherwise using a fallback generic flatpak icon

## 2026-12-04 02:01 — session ses_dc14
- - Any sufficiently relevant changes must be reflected in the file.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- - ODRS ratings now use a **star icon + 1–5 dropdown** instead of five clickable stars.

## 2026-12-04 02:36 — session ses_dc14
- `cargo check` and `git diff --check` also pass.
- - aggregate placement before/after install,
- - The ODRS aggregate rating (`★ 4.0 (12)`) now lives in the review row, next to the dropdown, instead of the separate top-right overlay.
- We should make it available for such cases.
- Note: the content scanner flagged invisible/format characters in the existing `src/translate_json.py`; I did not modify that file.
- The problem was that the aggregate ratings were never used in place of the star marker - that just didn't work - and the new aggregate ratings and review element should be displayed where the current aggregate ratings are, but it's being displayed where the old review elements were.

## 2026-12-04 03:30 — session ses_dc10
- - All changes must remain **uncommitted** in the working directory.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- - Warns with BIOS-specific actions when TPM, IOMMU, Secure Boot, or measured boot still need attention.
- - Hidden on **gregOS** (`!gregos`), plus `!steamos` and `!cachy` because those platforms require their own signed-kernel flows.
- We need to make a new script for the

## 2026-12-04 04:05 — session ses_dc0e
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- export PKG_CONFIG_PATH
- Ensure memory safety and performance, and that any new code added or dependency introduced is done so in accordance to Rust 1.75, which is the oldest version we support.
- Now, we need a package overlay-type fix (like
- - Uses `$HOME` instead of the old hardcoded `/home/$USER` path.

## 2026-12-04 05:36 — session ses_dc08
- - All changes must remain **uncommitted** in the working directory.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- Querying https://repo.radeon.com/amdgpu-install/ for available release versions...
- Processing triggers for man-db (2.12.0-4build2) ...
- Considering AMD's installer is not open source, I've decided to just make the script no longer available for Zorin.

## 2026-12-04 09:43 — session ses_dbfa
- - Any sufficiently relevant changes must be reflected in the file.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- It should switch to from the existing direct search to fuzzy search if there are no partial or exact matches to the search key.

## 2026-12-04 11:53 — session ses_dbfa
- - `cargo check --manifest-path src/catalog-rs/Cargo.toml --tests`
- - AUR, Homebrew, Nix search: Installation only.
- Investigated the cause: the first filter menu build was loading the runtime AppStream catalog and scanning every entry payload to discover source metadata.
- - Standard search: all three filter groups.
- Implemented the remaining fixes.
- Also added a Rust `available_sources()` catalog method so source options reflect the actual currently available catalog sources.
- Searching within special categories should only allow filters if it makes sense, like category filtering under the special appimages category search, while installed features view search shouldn't have any filtering options.
- - The TUI keeps its terminal-friendly `▾` control because it cannot load GTK icon themes.

## 2026-12-04 12:14 — session ses_dbfa
- - Any sufficiently relevant changes must be reflected in the file.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- Now the only thing left to do of this task is still the dynamic search bar size, which still doesn't work.

## 2026-12-04 12:16 — session ses_dbfa
- Verified with the reset harness, search-width regression test, and `compileall`.
- - GUI: `_clear_search_results()` resets Category, Source, and Installation back to their “All” states before returning to the previous view.
- Root cause: GTK computes `GtkEntry`’s natural width from `max-width-chars` when that property is set, and the header layout also needed an explicit resize request after each text change.
- It should resize regardless if the search was triggered so it takes the first characters into consideration, too.
- Almost there: now it is the expected size with the placeholder, however it doesn't follow the size of what is being typed on it.
- Root cause: GTK3’s `GtkEntry` natural width follows `max-width-chars` whenever that property is set.

## 2026-12-04 12:32 — session ses_dbfa
- Root cause of the warnings: `GtkEditable`’s `insert-text`/`delete-text` signals trigger a known PyGObject marshalling bug (`g_value_get_int` assertion) when connected from Python.
- **Updates happened too late during real typing.** The resize handler is now also connected after `insert-text`/`delete-text`, so it recalculates immediately after each typed character instead of waiting for a later search signal.
- return Gio.Application.run(self, *args, **kwargs)
- The bar was still effectively waiting because the minimum width was 6 characters, so the first several keystrokes all mapped to the same width.
- /usr/lib64/python3.15/site-packages/gi/overrides/Gio.py:139: Warning: g_value_get_int: assertion 'G_VALUE_HOLDS_INT (value)' failed
- /var/home/psygreg/Projetos/linuxtoys/p3/app/window_nav.py:1118: Warning: g_value_get_int: assertion 'G_VALUE_HOLDS_INT (value)' failed
- We should add a 300ms debounce to search to prevent this.
- Fixed both the warning spam and the remaining sizing behavior.

## 2026-12-04 12:37 — session ses_dbfa
- - Preserved each file’s existing formatting and key order.
- - `cargo check --manifest-path src/catalog-rs/Cargo.toml --tests`
- - `test_search_filters_lt.py`
- Fixed the GUI search bar so it now follows typed text.
- Just one final adjustment: the filters set should reset when the user leaves the search.

## 2026-12-04 13:05 — session ses_dbed
- - All changes must remain **uncommitted** in the working directory.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- I'll start by reading the project guidance and investigating the installed features view.

## 2026-12-04 13:15 — session ses_dbed
- The primary cause is repeated filesystem/PATH probes.
- Let me find the remaining per-open work.
- The profile pinpoints it: `installed_source()` probes `which("nix")` / `which("brew")` tens of thousands of times per refresh.
- The parser memoization key includes the translations object identity; my harness was passing a fresh dict each time.
- Before changing the view's filtering, let me verify that the AppStream installed-entry path covers everything the full 40k scan finds.

## 2026-12-04 13:33 — session ses_dbed
- The executable cache needs invalidation on the post-install checks in the URI, MCP, and manifest bootstrap flows, otherwise a fresh install could be missed.
- Now I'll verify the optimized logic produces identical installed/removable decisions across the whole catalog.
- I found one remaining self-invalidation: the population increments the cache generation after building the removable state, so the first refresh still recomputes.
- The remaining ~100 ms in `installed_nix_entries` comes from rebuilding the Nix merge-identity index for every Nix row.

## 2026-12-04 16:55 — session ses_dbe0
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- ## 🧪 Testing Requirement
- : "${_eac2_tainted:=The running kernel is tainted by an unsigned module.
- : "${_eac2_attention_handheld:=Handheld device: EAC2 setup is not supported on handhelds, because kernel lo

## 2026-12-04 22:46 — session ses_dbcc
- # for version comparison
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- MESA-LOADER: failed to open dri: /run/opengl-driver/lib/gbm/dri_gbm.so: não é possível abrir arquivo compartilhado: Arquivo ou diretório inexistente (search paths /run/opengl-driver/lib/gbm, suffix _gbm)

## 2026-12-04 23:15 — session ses_dbcc
- ### What the errors actually were
- - **Unchecked failures** — `curl | bash` masked download failures, and `wget`/`tar`/installer errors did not stop the script, so it could still report success and open the WebUI.
- - Repairs `/etc/udev/rules.d` permissions after the immutable installer, including already-damaged systems, with an `EXIT` trap for mid-install failures.
- Requirements: https://www.easy.ac/support/articles#linux-setup
- - `build_files/nix-host-graphics.sh` — now copies 64-bit and 32-bit GBM backends into `lib/gbm/`:
- - Updated `.ai/ARCHITECTURE.md`.
- - Resolves the actual amd64/x86_64 `.tar.gz` asset URL from the GitHub release API.
- Since `jq` is a declared runtime dependency of LinuxToys (and bundled in the AppImage/Nix package), I restored it for the release metadata parsing instead of the brittle `grep`/`cut` approach.
- It was also wrong on the measured boot and kernel module signature checks, I suspect because we didn't set an exception for the Universal Blue keys, which are also considered 'well known' (accepted) by EAC despite not being a first-party CA like Canonical for Ubuntu.

## 2026-12-05 00:05 — session ses_dbc7
- - All changes must remain **uncommitted** in the working directory.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- run0-sudo (systemd) authenticates every command through
- # Homebrew's non-interactive installer probes sudo with `sudo -n -v` and
- It should also prefer polkit like the rest of the app now does instead of sudo for privilege escalation, unless somehow homebrew itself requires sudo.

## 2026-12-05 00:46 — session ses_dbc5
- - Any sufficiently relevant changes must be reflected in the file.
- - **Rust:** Follow Rust best practices (e.g., idiomatic usage, error handling via `Result`).
- Now let me find the internal dialog system and any remaining zenity usage.
- Can you check if there are still any dialogs within the app using zenity instead of our new internal dialog system, and if found, redirect them?

## 2026-12-05 00:49 — session ses_dbc5
- Let me inspect the library's dialog helpers for any that still build zenity command lines internally rather than calling the internal dialog commands directly.
- Let me check for any script or Python code invoking the compatibility subcommand or a `dialog_prompt.py` process directly.
- Let me build a small temporary harness to prove the redirection works — both statically (no external invocations) and functionally (the `zenity` bridge routes into the internal engine).
- Let me run an exhaustive tree-wide scan (all file types, hidden files included) to rule out anything the indexed search may have skipped.
- Let me also check for zenity-flag patterns used without the binary name, to catch any partially migrated script.

## 2026-12-05 02:47 — session ses_dbbe
- Errors were encountered while processing:
- Insecure directory in $ENV{PATH} while running with -T switch at /usr/share/perl5/Debian/AdduserLogging.pm line 161.

## 2026-12-05 03:04 — session ses_dbbd
- - All changes must remain **uncommitted** in the working directory.
- A few issues can be found on a single report:
- /home/elizeusantos/.local/share/applications/linuxtoys-appimage.community.monot.desktop: error: value "https://appimage.github.io/database/Monot/icons/128x128/monot.png" for key "Icon" in group "Desktop Entry" looks like a relative path, instead of being an absolute path to an icon or an icon name

## 2026-12-05 03:14 — session ses_dbbd
- - Healing test: overwrite that desktop file's Icon= line with the original https URL while keeping Name/Exec equal, call desktop_shortcut again, assert the URL is replaced with an absolute local path.
- ### Observation (not caused by this verification)
- - python3 -m py_compile p3/app/appimage_catalog.py p3/app/updater/update_helper.py p3/app/updater/version_gate.py
- Verify uncommitted changes in /var/home/psygreg/Projetos/linuxtoys without modifying repository files.
- Extract the `_lt_fetch_latest_release_web` function from /var/home/psygreg/Projetos/linuxtoys/install.sh into /tmp/opencode/lt-release-web.sh (use awk/sed between its definition and the closing brace), source it in bash, then call `_lt_fetch_latest_release_web` and pipe its output into python3 to assert:
- Do not commit, stage, or edit any tracked file.
- Initial `git status` listed 6 modified files; later scans showed `.ai/ARCHITECTURE.md` also modified (12 lines changed).
- Also verify the commit-page fallback regex used by architecture_prepare against https://github.com/psygreg/linuxtoys/releases/tag/<tag>: fetch the page and assert it finds a 40-hex commit SHA.
- - tag_name is nonempty (expected 7.13.x or newer)

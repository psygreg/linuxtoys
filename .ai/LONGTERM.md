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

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

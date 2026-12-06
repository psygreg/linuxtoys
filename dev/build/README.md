# Build System Documentation

This directory is reserved exclusively for **build scripts**. Please do not place libraries or other types of files here.

## Development Instructions

If you modify any script or create new ones, it is **OBLIGATORY** to always use `ROOT_DIR` to avoid commands like `cd ./` or `../`, as this can complicate development and pollute the code.

If you need to output logs, you must use the `_msg` function by sourcing:
`source "$ROOT_DIR/dev/libs/utils.lib"`

## For Usage

All `build.sh` files are automated CLI scripts to build the respective systems.

**Example usage:**
```bash
bash build.sh (version) (path)
```

## Build Targets

- **copr/**: Build RPM packages for Fedora/COPR (requires Fedora distrobox container). Builds natively on x86_64 and aarch64 hosts — the spec's `ExclusiveArch` declares both and `rpmbuild` refuses anything else; the binary package always carries the build host's architecture. `submit.sh <version> <src.rpm>` submits the release's `.src.rpm` to the `psygreg/linuxtoys` COPR project with `copr-cli`: it verifies the source RPM's name/version, submits asynchronously by default (`--wait` monitors the build, `--dry-run` prints the command) and reads credentials from `COPR_CONFIG_6M` (raw or base64 `~/.config/copr` contents) or `COPR_CONFIG_FILE`; `COPR_PROJECT` overrides the target project.
- **deb/**: Build DEB packages for Debian/Ubuntu (requires Debian distrobox container). `build.sh --binary-only <version> <output>` prepares the standard source tree but builds only the native binary package (no source upload, no Launchpad duplicate guard, no dput) — the release-workflow path for the second architecture leg. `build.sh --native <version> <output>` builds a local native-only DEB on this host instead (no signing/upload) — the ARM64 development build path: the host must be Linux with a matching dpkg architecture, the reviewed script bundle must validate, and the finished package is payload-verified (`package.py` + `architecture_cli.py`). `debian/control` declares `Architecture: any`, so a source upload to the PPA produces binaries for every architecture enabled there.
- **pkg/**: Build AUR packages for Arch Linux (requires Arch distrobox container). The PKGBUILD `arch` array covers `x86_64` and `aarch64`; the binary package name follows the build host's CARCH. `aur-publish.sh <version> <tarball>` publishes the `linuxtoys-bin` AUR package from the release tarball: it derives the PKGBUILD from the canonical one (dependencies and build functions stay in sync), regenerates `.SRCINFO` with `makepkg --printsrcinfo`, refuses version downgrades and no-ops when the AUR is already current. AUR credentials come from `AUR_KEY_FILE`/`AUR_KNOWN_HOSTS_FILE` (the release workflow maps the `AUR_KEY`/`AUR_KNOWN_HOSTS` repository secrets to them); `AUR_GIT_URL` and `--dry-run` allow local testing.
- **appimage/**: Build the universal AppImage via pkgforge quick-sharun. The artifact name is pinned from the build host's `uname -m` (`LinuxToys-<v>-<arch>.AppImage`); quick-sharun downloads arch-matched sharun/appimagetool artifacts with pinned checksums.

> [!WARNING]
> The distrobox-backed targets (`copr/`, `deb/`, `pkg/`) require their matching container to be correctly configured with all dependencies installed for the build to succeed.
>
> The AppImage target additionally requires the **Arch build host/container** to have `python-requests` and `python-gobject` installed: `DEPLOY_PYTHON` makes quick-sharun copy the host's `/usr/lib/python3.x` (site-packages included) into the AppImage, so the host's Python environment is what users get. `dev/build/appimage/build.sh` verifies both packages before and after deployment.

# LinuxToys

[LinuxToys](https://linux.toys) is a software distribution platform for Linux systems. It aims to make powerful Linux functionality simple and accessible to all users through an intuitive interface, and enable developers to ship their apps consistently and reliably by giving them control over the installation process of their apps, all in one solution for dozens of Linux distributions.

LinuxToys is available for **x86-64** and **AArch64 (ARM64)** processor architectures and is architecture-aware.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="src/screenshot-dark.webp">
  <img alt="LinuxToys Screenshot" src="src/screenshot-light.webp">
</picture>

## Compatibility

LinuxToys is compatible with the following Linux distributions, provided they are *running their **latest** stable versions*:

*   **Debian** and derivatives (PikaOS, LMDE, Tuxedo, etc.)
*   **Ubuntu** and derivatives (Ubuntu flavours, Mint, Zorin, etc.)
*   **Fedora** and derivatives (Nobara, Ultramarine and spins)
*   **Red Hat Enterprise Linux** and similars (CentOS Stream, AlmaLinux, etc.)
*   **Arch Linux** and derivatives (EndeavourOS, CachyOS, etc.)
*   **Manjaro** and **Big Linux**
*   **OpenSUSE** (Leap, Slowroll and Tumbleweed)
*   Fedora-based **Atomic Distributions** (Atomic Fedora, `rpm-ostree` Universal Blue images like Bazzite and Aurora)
*   **Solus**
*   **Deepin**
*   **SteamOS**, **Bluefin Dakota**, **Gnome OS** and **KDE Linux**
*   **NixOS** and NixOS derivatives (through the project flake)

Support for non-systemd init systems is limited, and some features of the app cannot be offered for them. On ARM, LinuxToys offers native packages, Flatpak, Snap, and Homebrew catalogs, and curated scripts that have declared ARM64 support explicitly. Privilege escalation uses **polkit first**, so systems without sudo are supported when a polkit agent and `pkexec` are available; sudo remains a compatibility fallback.

## Installation

### Automatic Installation

The simplest way to install LinuxToys is by using the automated installation script. Open your terminal and run:

```bash
curl -fsSL https://linux.toys/install.sh | bash
```

This will automatically pick the correct package option for your distribution and install it.

### Manual Installation

If you prefer to review the script before running it, you can download and execute it manually:

```bash
curl -fsSLJO https://linux.toys/install.sh
chmod +x install.sh
./install.sh
```

You may also pick the package that suits your system best yourself.

### Official Repositories

LinuxToys is available in several official and community repositories for easier package management.

#### Ubuntu (PPA)

You can install LinuxToys from our official PPA on [Launchpad](https://launchpad.net/~psygreg/+archive/ubuntu/linuxtoys):

```bash
sudo add-apt-repository ppa:psygreg/linuxtoys
sudo apt update
sudo apt install linuxtoys
```

#### Fedora / RHEL / OpenSUSE (COPR)

Packages are available via [Fedora COPR](https://copr.fedorainfracloud.org/coprs/psygreg/linuxtoys/) for the latest releases of AlmaLinux, Fedora and RHEL.

**For Standard Systems:**

```bash
sudo dnf copr enable psygreg/linuxtoys
sudo dnf install linuxtoys
```

**For Atomic Systems (Fedora Atomic, Universal Blue):**

```bash
curl -fsSL https://copr.fedorainfracloud.org/coprs/psygreg/linuxtoys/repo/fedora-$(rpm -E %fedora)/psygreg-linuxtoys-fedora-$(rpm -E %fedora).repo | sudo tee /etc/yum.repos.d/psygreg-linuxtoys-fedora-$(rpm -E %fedora).repo
sudo rpm-ostree install linuxtoys
```

#### Arch Linux (AUR)

Arch Linux users can install the `linuxtoys-bin` package from the [AUR](https://aur.archlinux.org/packages/linuxtoys-bin):

```bash
git clone https://aur.archlinux.org/linuxtoys-bin.git
cd linuxtoys-bin
makepkg -si
```

#### NixOS (flake)

The `install.sh` installer detects NixOS (and derivatives) and installs the project flake into the user's Nix profile. You can do the same directly:

```bash
nix profile install github:psygreg/linuxtoys
```

For a declarative NixOS configuration, add the flake as an input and either install the package:

```nix
{
  inputs.linuxtoys.url = "github:psygreg/linuxtoys";

  # in your NixOS configuration
  environment.systemPackages = [
    inputs.linuxtoys.packages.${pkgs.stdenv.hostPlatform.system}.default
  ];
}
```

or use the bundled module:

```nix
{
  imports = [ inputs.linuxtoys.nixosModules.default ];
  programs.linuxtoys.enable = true;
}
```

`nix run github:psygreg/linuxtoys` runs it without installing. On Nix, LinuxToys is updated by `nix profile upgrade` or your NixOS rebuild; its self-updater and outdated-version gate stay inactive for Nix installs.

On non-NixOS hosts the Nix subsystem configures Home Manager's GPU integration. Proprietary NVIDIA hosts get the exact host driver version pinned into a generated `linuxtoys-nvidia.nix` (the upstream `.run` hash is fetched once per driver version and refreshed after system updates; `LINUXTOYS_NIX_NVIDIA_SHA256` skips the download, and `LINUXTOYS_NIX_NVIDIA=0` keeps the Mesa fallback). Home Manager 25.11 or newer is required for the NVIDIA target; older releases keep the Mesa fallback. Mesa hosts keep the default target. On multi-GPU hosts LinuxToys also configures Home Manager's PRIME offloading: `linuxtoys-gpu-offload.nix` installs the `prime-offload` helper with the `nvidia` profile when the secondary GPU is a proprietary NVIDIA card, or the `mesa` profile (with the secondary GPU's PCI id as `DRI_PRIME`) otherwise; run `prime-offload <command>` to start an application on that secondary GPU. The login check rescans the GPU set, so an eGPU/docking change adds or removes the helper automatically. Nix applications find `/run/opengl-driver` through their own RUNPATH, so LinuxToys never exports Nix driver paths into `/etc/environment` or shell profiles — doing that made host applications such as KWin load the Nix driver copy on NVIDIA systems. A user-level `linuxtoys-nix-gpu-refresh.service` is enabled after setup; at graphical login it checks the loaded driver and refreshes the pin, PRIME profile and 32-bit bundle only when stale (a cancelled sudo prompt is retried at the next login or setup). On non-NixOS x86_64 hosts the subsystem also builds a 32-bit host GPU bundle and bind-mounts it at `/run/opengl-driver-32`, so 32-bit Wine/Proton applications get the same kernel-matched drivers as 64-bit ones. The bundle includes NVIDIA userspace libraries when present, plus the host VA-API/VDPAU drivers, but never the host `libva`/`libvdpau` loaders: Nix's own patched loaders must search the bundle, and a host loader would shadow them and look in the distribution's driver directories, where the Nix loader cannot resolve host-only dependencies such as iHD's `libigdgmm`, silently disabling hardware encoding. It also excludes the nvidia-settings GTK plugin (`libnvidia-gtk3`) so host GTK/GLib/GIO never enters the driver tree, and its dependency closure skips only exact core glibc SONAMEs so real dependencies such as libmount, libcairo and libcrypto stay included. It is refreshed when the host driver files change; legacy global environment exports from older releases are removed automatically.

On gregOS images (`gregos`, `gregos-nvidia`, `gregos-nvidia-open`, `gregos-nova`) the image already provides `/run/opengl-driver`; LinuxToys keeps Home Manager's genericLinux GPU target disabled and removes stale non-GregOS GPU setup left by older releases.

The profile install is per-user. On NixOS, use the module or `environment.systemPackages` for desktop-menu integration; if you prefer the profile route, make sure `~/.nix-profile/share` is part of your session's `XDG_DATA_DIRS` (the automatic installer also mirrors the entry and icon into `~/.local/share`).

## SteamOS and usage without installation

You may use the AppImage available at the latest release to use LinuxToys without requiring installation. For SteamOS, the automatic installer will integrate this AppImage using *Gear Lever*.

## MCP Agent Server

LinuxToys ships with an opt-in **MCP (Model Context Protocol) server** that lets AI agents use the app on your behalf, like a user would: browse and search the catalog, read app pages (descriptions, screenshots, donation and purchase links), install and remove apps, clean up the leftover data of uninstalled Flatpak apps, run the full system update or LinuxToys' own self-update, handle script questions and warnings (the agent asks the user before the run and relays prompts, warnings and fatal dialogs), translate descriptions, and change settings such as automatic updates, automatic bug reports and language.

- **Off by default.** Turn it on from the app menu (☰) with the *MCP Agent Server* toggle.
- **Runs as a systemd user service** (`linuxtoys-mcp.service`): installed with the app, enabled only when you toggle it, and started automatically with your session from then on. It never registers the GUI's application identity, so the app keeps launching normally through every other method.
- **Your credentials stay yours.** When an installation needs root, the usual `askpass` password dialog appears on *your* screen — the agent never sees or handles credentials. The server listens only on `127.0.0.1`, and agents authenticate with a per-install token stored at `~/.config/linuxtoys/mcp-token`.

Agents connect over MCP Streamable HTTP at `http://127.0.0.1:7420/mcp` (port configurable in `~/.config/linuxtoys/settings.conf`, `[mcp] port`). The bundled skill documents the endpoint, authentication, tool set and server behavior; you can also install it manually to any agent that supports skills — it is bundled inside the app (`/usr/share/linuxtoys/app/mcp_skill/SKILL.md`) and written to detected agents' skill directories when you enable the server.

## Suggestions, feature requests and other topics

For suggestions, feature requests and issue reports that for any reason are not possible to send through the LinuxToys bug reporting system, please refer to the [Discussions](https://github.com/psygreg/linuxtoys/discussions).

## Development [GIT](https://github.com/psygreg/linuxtoys/)

For running the application from source, please follow these steps.

### Prerequisites

Ensure your system has the necessary dependencies installed. Those will include build dependencies and python virtual environment setup.

**Debian/Ubuntu:**
```bash
sudo apt install -y bash git curl wget appstream libappstream5 python3 python3-gi python3-requests libgtk-3-0 gir1.2-gtk-3.0 gir1.2-vte-2.91 gir1.2-appstream-1.0 cargo python3-dev python3-maturin python3-venv pkgconf libgtk-3-dev patchelf
```

**Fedora/RHEL:**
```bash
sudo dnf install -y bash git curl wget appstream appstream-data python3 python3-gobject python3-requests gtk3 vte291 cargo python3-devel maturin gtk3-devel pkgconf-pkg-config patchelf
```

**Arch Linux:**
```bash
sudo pacman -S --noconfirm bash git curl wget appstream archlinux-appstream-data python python-gobject python-requests gtk3 vte3 cargo maturin pkgconf patchelf
```

**OpenSUSE:**
```bash
sudo zypper in -y bash git curl wget libappstream5 python3 python3-gobject python3-requests gtk3 libvte-2_91-0 typelib-1_0-Vte-2.91 typelib-1_0-AppStream-1_0 cargo python3-devel python3-maturin gtk3-devel pkgconf-pkg-config patchelf
```

**Solus:**
```bash
sudo eopkg it -y git curl wget appstream python3 python-gobject python-requests libvte rust python-devel pkg-config gtk3-devel patchelf
```
> For Solus, you will have to install `maturin` using `pip` on the virtual environment you will set up in the next steps.

**Nix / NixOS:**
The repository flake provides Python, GTK3, VTE, AppStream, the Rust toolchain, maturin and the typelib/icon environment used by the app. After cloning the repository (next section), run from its root:

```bash
nix develop
```

Then continue with the build steps below from inside the development shell; the manual virtualenv setup is not needed there.

### Cloning and Running

**Clone the repository:**
```bash
git clone --depth=1 https://github.com/psygreg/linuxtoys.git
cd linuxtoys
```

#### Build rust libraries for development
Start by setting up a python virtual environment for maturin, from the repository root:
```bash
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
```
Then compile the libraries with the script:
```bash
./build-rust.sh develop
```
> The compiled rust library for development and testing, virtual environment files and building artifacts are automatically ignored by the repository if you follow this procedure correctly.

**Run the application:**
```bash
p3/linuxtoys.py
```

For developers who wish to contribute, check our documentation, please refer to the [Contribution Guidelines](CONTRIBUTING.md).

To distribute your app through LinuxToys, check out the [Developer Portal](https://dev.linux.toys).

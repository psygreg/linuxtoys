#!/usr/bin/env python3
"""Small shell entry point for the shared architecture policy; exits 1 on refusal."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.architecture import (
    ArchitectureError,
    asset_architectures,
    canonical_package_architecture,
    host,
    label,
    normalize,
    pkgbuild_architectures,
    pkgbuild_builds_natively,
    require_native,
    require_script_path,
    resolve_hook_path,
    select_asset,
)
from app.architecture_files import validate_files, validate_tree
from app.architecture_flatpak import _ExtensionSkip, extension_plan, resolve_refs


# AUR metadata endpoints. pacman's sync databases never cover the AUR, so the
# RPC is the authoritative existence source for AUR-only targets; the RPC does
# not expose an arch field, so the PKGBUILD's static arch array is the ISA
# evidence (architecture.pkgbuild_architectures reads it without evaluating it).
_AUR_RPC_URL = "https://aur.archlinux.org/rpc/v5/info"
_AUR_PKGBUILD_URL = "https://aur.archlinux.org/cgit/aur.git/plain/PKGBUILD"
_AUR_HEADERS = {"User-Agent": "LinuxToys-Architecture-preflight"}
_AUR_REQUEST_TIMEOUT = 30
_AUR_NAME = re.compile(r"[A-Za-z0-9@._+:-]+")

# Arch's official package metadata, the authoritative multilib-residence
# source for the repository-disabled recovery marker below.
_ARCH_PACKAGES_API_URL = "https://archlinux.org/packages/search/json/"

# Deadline for the one metadata-fetching retry of the cache-only package
# preflights: repo metadata for a freshly added repository can be slow on
# metered or distant mirrors, so this is deliberately longer than the cache
# listing's 30 s.
_METADATA_FETCH_TIMEOUT = 120

# 32-bit x86 build labels: rpm names them i386..i686, apt/dpkg names its one
# multiarch architecture i386. On x86_64 hosts both managers resolve such
# builds for an explicit multilib request (name.i686 / name:i386) once the
# 32-bit architecture is enabled, so the request is judged by metadata
# availability, not by the bare-name native rule; on aarch64 hosts the same
# request stays a policy refusal.
_X86_32_LABELS = frozenset({"i386", "i486", "i586", "i686"})
_APT_X86_32_LABELS = frozenset({"i386"})

# rpm arch-qualified package names (name.arch): the suffix is the package's
# own build label, and on rpm it doubles as the syntax for an explicit
# multilib request. The suffix must be a known label (python3.12 does not
# qualify; libstdc++.i686 does), and the x86-32 labels fold into one family:
# on x86_64 hosts the dnf backend resolves and installs the 32-bit sibling
# from the same repositories without any configuration.
_RPM_ARCH_QUALIFIED = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9+._-]*?)\."
    r"(?P<arch>x86_64|i386|i486|i586|i686|aarch64|noarch)$"
)


def _rpm_qualified_arch(package: str) -> str | None:
    """Return the rpm build label of an arch-qualified name, or None."""
    match = _RPM_ARCH_QUALIFIED.match(package)
    return match.group("arch") if match else None


def _apt_qualified_arch(package: str) -> str | None:
    """Return apt's explicit multiarch label of an arch-qualified name, or None.

    Only dpkg's i386 label qualifies: it is apt's multiarch syntax on x86_64
    hosts (``libc6:i386``), the apt counterpart of rpm's ``name.i686``. Any
    other suffix stays with the native-label gate, so foreign requests such as
    ``foo:arm64`` on x86_64 keep the policy refusal.
    """
    if ":" not in package:
        return None
    label = package.rsplit(":", 1)[1].strip().lower()
    return label if label in _APT_X86_32_LABELS else None


def _arch_installable(qualified: str, host_arch: str) -> bool:
    """Whether an arch-qualified request can resolve for this host at all."""
    if qualified == "noarch":
        return True
    if qualified in _X86_32_LABELS:
        return host_arch == "x86_64"
    return qualified == host_arch


class _PolicyRefusal(ArchitectureError):
    """A refusal that fresh repository metadata can never cure.

    Invalid package options, explicit foreign-ISA requests and unsupported
    backends fail before any metadata is consulted; the install path's
    metadata-recovery wrappers (packages.bash) use the distinct exit code to
    refresh only on availability refusals, so a request that can never pass
    is still refused without authenticating.
    """


def _aur_get(url: str) -> bytes:
    """Fetch one HTTPS AUR resource; every failure raises ArchitectureError."""
    request = urllib.request.Request(url, headers=_AUR_HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=_AUR_REQUEST_TIMEOUT) as response:
            return response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise ArchitectureError(f"Could not fetch {url}: {error}") from error


def _aur_rpc_info(package: str) -> list[dict[str, Any]]:
    """Return the AUR RPC info records for one exact package name."""
    url = f"{_AUR_RPC_URL}?arg[]={urllib.parse.quote(package, safe='')}"
    try:
        payload = json.loads(_aur_get(url).decode("utf-8", "replace"))
    except ValueError as error:
        raise ArchitectureError(
            f"The AUR metadata for {package} is unreadable"
        ) from error
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise ArchitectureError(f"The AUR metadata for {package} is unreadable")
    return [item for item in results if isinstance(item, dict)]


def _aur_candidate(package: str, machine: str) -> None:
    """Preflight one AUR-only package before the paru/pamac build route.

    ``pacman -Si`` is authoritative for sync repositories and never covers the
    AUR, so a missing target is an AUR-only candidate exactly where
    ``pkg_install`` routes one to a helper build (the pacman-driven arch
    family; SteamOS-family hosts have no AUR route). Existence is verified
    against the AUR RPC and the PKGBUILD's static ``arch`` array against the
    host; anything unreadable, foreign or missing is refused before a helper
    could attempt the build.
    """
    try:
        from app.compat import native_package_family
    except ImportError as error:  # staged preflights never take this route
        raise ArchitectureError(
            f"The AUR route could not be verified for {package}: {error}"
        ) from error
    if native_package_family() != "arch":
        raise ArchitectureError(f"No available package metadata for {package}")
    if not _AUR_NAME.fullmatch(package):
        raise ArchitectureError(f"Unsafe AUR package name: {package!r}")
    matches = [
        item for item in _aur_rpc_info(package) if item.get("Name") == package
    ]
    if not matches:
        raise ArchitectureError(
            f"{package} is not available from the pacman repositories or the AUR"
        )
    pkgbase = matches[0].get("PackageBase")
    if not isinstance(pkgbase, str) or not _AUR_NAME.fullmatch(pkgbase):
        raise ArchitectureError(f"The AUR package base for {package} is unreadable")
    pkgbuild = _aur_get(
        f"{_AUR_PKGBUILD_URL}?h={urllib.parse.quote(pkgbase, safe='')}"
    ).decode("utf-8", "replace")
    declared = pkgbuild_architectures(pkgbuild)
    if declared is None:
        raise ArchitectureError(
            f"The AUR PKGBUILD for {package} has no readable arch array"
        )
    if not declared:
        raise ArchitectureError(
            f"The AUR PKGBUILD for {package} declares no architectures"
        )
    if not pkgbuild_builds_natively(declared, machine):
        raise ArchitectureError(
            f"No native candidate for {package} in the AUR: PKGBUILD arch="
            + ", ".join(declared)
        )


def apt_plan(packages: list[str]) -> None:
    """Validate APT's complete simulated installation plan, including dependencies.

    A planned 32-bit x86 package is a legitimate multilib/deb multiarch
    resolution on x86_64 hosts: apt only selects one when the i386 architecture
    was enabled (`dpkg --add-architecture i386`) and the requested package (or
    its dependency/recommendation) names it, and the host can execute 32-bit
    code. Foreign non-x86 labels still refuse the whole plan. On aarch64 hosts
    the same planned label stays refused.

    Removals are part of the plan apt actually executes when a package
    transition replaces its predecessor (the NVIDIA driver branches are the
    common case: installing nvidia-driver-620-open removes the 595 packages).
    The gated command is a plain `apt-get install`, so the simulation must not
    pass --no-remove: doing so rejected valid replacements with apt's
    "Packages need to be removed but remove is disabled" before the install
    could ever run.
    """
    arch = host()

    def _require_planned(label: str) -> None:
        token = canonical_package_architecture(label)
        if arch.value == "x86_64" and token in _APT_X86_32_LABELS:
            return
        require_native([token], arch.value)

    try:
        result = subprocess.run(
            ["apt-get", "--simulate", "install", *packages],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired as error:
        raise ArchitectureError(
            f"apt did not finish planning the install of {', '.join(packages)} "
            "within 60s"
        ) from error
    except subprocess.CalledProcessError as error:
        # A bare exit status says nothing: apt reports what it could not
        # satisfy on stdout (the unmet-dependencies table) and stderr, both
        # captured here. The refusal must carry the actual reason so an
        # unavailable dependency is diagnosable instead of reading as a
        # refused or unverified payload. The diagnostic subclass lets the
        # caller annotate unresolvable names without tagging infrastructure
        # failures (timeouts) with repository advice.
        raise _AptPlanDiagnostic(
            f"apt cannot plan the install of {', '.join(packages)}: "
            + _apt_plan_diagnostics(error)
        ) from error
    for line in (result.stdout or "").splitlines():
        if not line.startswith("Inst "):
            continue
        package = line.split()[1]
        if ":" in package:
            _require_planned(package.rsplit(":", 1)[1])
        # Newer APT (e.g. Debian 13) appends an optional trailing reason group
        # after the closing paren: "... Debian:13.7/stable [amd64]) []".
        match = re.search(r"\[([^] ]+)\]\)(?:\s*\[[^]]*\])?\s*$", line)
        if not match:
            raise ArchitectureError(
                f"APT did not identify the planned architecture for {package}"
            )
        if match[1] != "all":
            _require_planned(match[1])


def _apt_plan_diagnostics(error: subprocess.CalledProcessError) -> str:
    """Extract apt's legible problem report from a failed simulation.

    The resolution problem lands on stdout (apt's unmet-dependencies table)
    and its summary on stderr; stdout otherwise carries planner noise. Keep
    every E:/W: line plus the "The following ..." report to its end, so the
    refusal names the packages and constraints apt could not satisfy.
    """
    problem: list[str] = []
    for stream in (error.stderr or "", error.stdout or ""):
        reporting = False
        for raw in stream.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith(("E:", "W:")):
                problem.append(line)
                reporting = False
                continue
            if line.startswith("The following "):
                reporting = True
            if reporting:
                problem.append(line)
    if problem:
        return " ".join(problem)
    return f"apt exited with status {error.returncode}"


def _tool_diagnostics(
    error: subprocess.CalledProcessError | subprocess.TimeoutExpired,
) -> str:
    """Summarize a failed metadata tool's captured output for a refusal.

    The bare exit status says nothing: managers print their reason ("E: No
    packages found", "package 'x' not found", repository/network failures)
    on stdout or stderr. Keep the informative lines so the refusal names the
    actual problem; fall back to the status when the tool stayed silent.
    """
    lines: list[str] = []
    for stream in (error.stderr, error.stdout):
        if isinstance(stream, bytes):
            stream = stream.decode("utf-8", "replace")
        if stream:
            lines.extend(line.strip() for line in stream.splitlines() if line.strip())
    summary = " | ".join(lines[-6:]) if lines else None
    if isinstance(error, subprocess.TimeoutExpired):
        return f"timed out after {error.timeout}s" + (f": {summary}" if summary else "")
    if summary:
        return summary
    status = getattr(error, "returncode", None)
    return f"exit status {status}" if status is not None else "no output captured"


class _AptPlanDiagnostic(ArchitectureError):
    """apt's own unmet-dependency report, not an infrastructure failure.

    The caller annotates unresolvable package names with repository guidance;
    a planning timeout is an infrastructure failure and must stay unannotated.
    """


# An apt plan failure curable only by enabling dpkg's i386 architecture: the
# report either names the foreign package by its bare name (Debian's contrib
# steam-installer depends on Valve's steam-libs-i386) or lists an unresolvable
# dependency/capability qualified with the :i386 multiarch suffix. The
# lookarounds keep substring matches off names that merely contain the label
# (steam-libs-i386-new, foo:i386-bar) and off whole-word suffixes that are no
# architecture qualifier at all; the lookahead requires a letter inside the
# name so epoch-like fragments (1:i386) — never package names, which must be
# at least two characters — stay off the marker.
_APT_FOREIGN_I386_NAME = re.compile(
    r"(?<![\w.+-])steam-libs-i386(?![\w.+-])"
    r"|(?<![\w.+-])(?=[\w.+-]*[a-z])[\w.+-]+:i386(?![\w.+-])"
)


def _apt_plan_missing_foreign_i386(diagnostic: str) -> bool:
    """Whether apt's failed plan is cured by dpkg's i386 architecture alone.

    Matches apt's unmet-dependency report against the i386-shaped failures
    above and verifies the host state (x86_64, i386 not yet among dpkg's
    foreign architectures), so the machine-readable recovery marker the
    metadata-recovery wrapper acts on is only emitted when enabling the
    architecture is actually the cure — refreshed metadata can never resolve
    such a plan, because the candidate exists solely in a foreign-architecture
    index dpkg has not been told to read.
    """
    if host().value != "x86_64" or not _APT_FOREIGN_I386_NAME.search(diagnostic):
        return False
    try:
        enabled = subprocess.run(
            ["dpkg", "--print-foreign-architectures"],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if enabled.returncode != 0:
        return False
    return "i386" not in enabled.stdout.split()


# Arch's multilib repository hosts the remaining official 32-bit companion
# packages (steam among them). The lib32-* family has been merging into the
# core and extra repositories (lib32-glibc now serves from core, wine from
# extra), so multilib residence is a small, shrinking set best judged against
# Arch's own package metadata instead of a hardcoded list: names that migrate
# out stop earning the recovery marker automatically, and a typo in a
# requested name fails the membership lookup exactly like a genuine
# non-multilib name.
def _multilib_plan_disabled(package: str) -> bool:
    """Whether pacman's missing candidate is cured by multilib alone.

    Mirrors the apt marker: verifies the host state (x86_64, no multilib
    repository among pacman-conf's listed repositories) and the package's
    official residence in the multilib repository against Arch's package
    metadata, so the machine-readable recovery marker the metadata-recovery
    wrapper acts on is only emitted when enabling the repository is actually
    the cure — refreshed metadata can never resolve such a plan, because the
    candidate exists solely in a repository pacman.conf has not been told to
    read. Any probe or metadata failure keeps the plain refusal and the AUR
    fallback.
    """
    if host().value != "x86_64":
        return False
    try:
        configured = subprocess.run(
            ["pacman-conf", "--repo-list"],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if configured.returncode != 0:
        return False
    if "multilib" in configured.stdout.split():
        return False
    # The API's repo= query filter is case-sensitive and expects "Multilib",
    # while the returned objects' repo field is lowercase "multilib".
    url = (
        f"{_ARCH_PACKAGES_API_URL}?name="
        f"{urllib.parse.quote(package, safe='')}&repo=Multilib"
    )
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=_AUR_HEADERS),
            timeout=_AUR_REQUEST_TIMEOUT,
        ) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("pkgname") == package
        and item.get("repo") == "multilib"
        for item in results
    )


# Deb822 and one-line APT sources that only carry a release's derived suites
# cannot resolve a package the base archive alone publishes. This is the
# Debian 13 host of issue #1673: trixie-backports and third-party remotes are
# configured, but the installer's main debian.sources was removed, so ufw and
# gufw read as nonexistent even though both live in Debian main.
_APT_DEBIAN_DERIVED_SUITES = (
    "-backports",
    "-updates",
    "-security",
    "-proposed-updates",
    "-experimental",
    "-debug",
    "-fasttrack",
)
_APT_DEBIAN_BASE_SUITES = frozenset(
    {"stable", "oldstable", "testing", "unstable", "sid"}
)


def _apt_debian_archive(uri: str) -> bool:
    """Whether an APT source URI points at a Debian archive or mirror.

    Official and mirror archives alike place the main distribution under a
    ``/debian`` path (https://deb.debian.org/debian, http://ftp.br.debian.org/
    debian, file:/srv/debian). Third-party remotes such as Steam, Chrome,
    Microsoft and Flathub use unrelated paths and never match.
    """
    path = urllib.parse.unquote(
        urllib.parse.urlsplit(uri.strip()).path
    ).rstrip("/").lower()
    return path == "/debian" or path.endswith("/debian")


def _apt_base_suite(suite: str, codename: str) -> bool:
    """Whether a Debian archive suite carries the release's base packages."""
    suite = suite.strip().lower()
    if not suite or "/" in suite:
        return False
    if suite == "experimental" or suite.endswith(_APT_DEBIAN_DERIVED_SUITES):
        return False
    if suite in _APT_DEBIAN_BASE_SUITES:
        return True
    return not codename or suite == codename.lower()


def _apt_deb822_paragraphs(text: str) -> Iterable[dict[str, str]]:
    """Yield the fields of each paragraph in a deb822 source file."""
    paragraph: dict[str, str] = {}
    field = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if paragraph:
                yield paragraph
                paragraph = {}
                field = ""
            continue
        if line.startswith("#"):
            continue
        if raw[:1].isspace() and field:
            paragraph[field] = f"{paragraph[field]} {line}".strip()
            continue
        if ":" not in line:
            field = ""
            continue
        key, value = line.split(":", 1)
        field = key.strip().lower()
        if field:
            value = value.strip()
            paragraph[field] = (
                f"{paragraph[field]} {value}".strip()
                if field in paragraph
                else value
            )
    if paragraph:
        yield paragraph


def _apt_source_file_has_base(path: Path, codename: str) -> bool:
    """Whether an APT source file enables a base Debian main suite."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if path.suffix == ".sources":
        for paragraph in _apt_deb822_paragraphs(text):
            if paragraph.get("enabled", "yes").strip().lower() in {
                "no",
                "false",
                "0",
            }:
                continue
            if "deb" not in paragraph.get("types", "deb").lower().split():
                continue
            components = paragraph.get("components", "main").lower().split()
            if "main" not in (components or ["main"]):
                continue
            uris = paragraph.get("uris", "").split()
            suites = paragraph.get("suites", "").split()
            if any(
                _apt_debian_archive(uri) and _apt_base_suite(suite, codename)
                for uri in uris
                for suite in suites
            ):
                return True
        return False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(
            r"^deb\s+(?:\[[^]]*\]\s+)?(\S+)\s+(\S+)(?:\s+(.*))?$", line
        )
        if not match:
            continue
        if "main" not in (match[3] or "main").split():
            continue
        if _apt_debian_archive(match[1]) and _apt_base_suite(match[2], codename):
            return True
    return False


def _debian_base_source_present(sources_root: Path, codename: str = "") -> bool:
    """Whether any enabled APT source carries Debian's base main suite.

    APT reads the main source list plus every ``*.list``/``*.sources`` file in
    ``sources.list.d``. Only enabled ``deb`` entries with the ``main``
    component count, so a backports-only, security-only, deb-src-only,
    disabled or third-party configuration still reports the base archive as
    missing.
    """
    files: list[Path] = []
    main = sources_root / "sources.list"
    if main.is_file():
        files.append(main)
    parts = sources_root / "sources.list.d"
    if parts.is_dir():
        files.extend(sorted(parts.glob("*.list")))
        files.extend(sorted(parts.glob("*.sources")))
    return any(_apt_source_file_has_base(path, codename) for path in files)


def _debian_proper(fields: dict[str, str]) -> bool:
    """Whether os-release fields identify Debian proper, not a derivative.

    ``ID=debian`` alone is not enough: Raspberry Pi OS reports it while serving
    its own ``/raspbian`` archive, and adding Debian's archive there would mix
    distributions. Official Debian os-release also points its home/support/
    bug URLs at debian.org; derivatives keep their own project URLs.
    """
    if fields.get("ID") != "debian":
        return False
    return any(
        "debian.org" in fields.get(key, "").lower()
        for key in ("HOME_URL", "SUPPORT_URL", "BUG_REPORT_URL")
    )


def _debian_base_repository_absent(
    sources_root: Path = Path("/etc/apt"),
    os_release: Path = Path("/etc/os-release"),
) -> bool:
    """Whether Debian proper has no enabled base main archive source.

    Derivatives (Ubuntu, Mint, Raspberry Pi OS, Deepin and others) keep their
    own archive layouts and are deliberately excluded.
    """
    fields: dict[str, str] = {}
    try:
        text = os_release.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        fields[key.strip()] = value
    if not _debian_proper(fields):
        return False
    return not _debian_base_source_present(
        sources_root, fields.get("VERSION_CODENAME", "")
    )


def _apt_lists_state() -> str:
    """Classify APT's package-list state for unavailable-package reports.

    The cache-only queries read whatever ``apt-get update`` last downloaded;
    a host whose lists were never synced (fresh system, wiped or repeatedly
    failing update) hides every package, not just an unavailable one. The
    list directory is world-readable, so the probe stays unprivileged and
    honors the configured ``Dir::State::lists`` path — ``apt-config`` reports
    that option relative to ``Dir::State`` by default (``lists/``), so the
    two are joined the way apt itself resolves them.
    """
    values: dict[str, str] = {}
    try:
        result = subprocess.run(
            [
                "apt-config", "shell",
                "LT_STATE_DIR", "Dir::State",
                "LT_LISTS", "Dir::State::lists",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "LC_ALL": "C"},
        )
        if result.returncode == 0:
            for match in re.finditer(
                r"^(LT_\w+)='?([^'\n]+)'?", result.stdout, re.M
            ):
                values[match[1]] = match[2]
    except (OSError, subprocess.SubprocessError):
        pass
    state_dir = values.get("LT_STATE_DIR") or "/var/lib/apt"
    if not state_dir.startswith("/"):
        state_dir = "/" + state_dir
    lists = values.get("LT_LISTS") or "lists/"
    if not lists.startswith("/"):
        lists = os.path.join(state_dir, lists)
    if glob.glob(os.path.join(lists.rstrip("/"), "*Packages*")):
        return "present"
    return "absent"


# One version-table line of `apt-cache policy`: a version label followed by a
# negative pin priority, e.g. "     2.78+ubuntu24.04 -10".
_APT_POLICY_NEGATIVE_VERSION = re.compile(r"^\s+\S+\s+-\d+\s*$")


def _apt_pinned_packages(packages: Iterable[str]) -> list[str]:
    """Requested names APT lists only under a negative preference pin.

    The pin keeps every listed version ineligible, so APT has no installation
    candidate. Linux Mint ships /etc/apt/preferences.d/nosnap.pref with
    ``Pin-Priority: -10`` for snapd. APT then reports the package as having no
    installation candidate although every version is in the downloaded lists;
    ``apt-cache show --no-all-versions`` hides the candidate, so the listing
    stage classifies the name as absent. ``apt-cache policy`` still prints the
    versions with their negative priority, which distinguishes that deliberate
    pin from a genuinely missing package (empty version table) and from a
    configuration that merely lacks a repository component.
    """
    pinned: list[str] = []
    for package in packages:
        try:
            result = subprocess.run(
                ["apt-cache", "policy", package],
                capture_output=True,
                text=True,
                timeout=30,
                env={**os.environ, "LC_ALL": "C"},
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        lines = (result.stdout or "").splitlines()
        if not any(
            line.strip().lower() == "candidate: (none)" for line in lines
        ):
            continue
        if any(_APT_POLICY_NEGATIVE_VERSION.match(line) for line in lines):
            pinned.append(package)
    return pinned


def _apt_unavailable_note(error: ArchitectureError, unlisted: list[str]) -> str:
    """Append the actionable cause to a plan refusal over invisible names.

    The candidate listing cannot see these names at all, so the refusal must
    not claim a native-candidate verdict that was never made: say why the
    plan could not resolve them instead — no downloaded metadata at all,
    metadata that simply does not carry the package (repository components
    such as Debian's contrib are not enabled by default), a Debian host whose
    sources omit the base archive entirely (only backports/third-party remotes
    are configured), or a negative pin that keeps an available package
    ineligible (Linux Mint's no-snap policy).
    """
    message = str(error)
    if not unlisted:
        return message
    if _debian_base_repository_absent():
        return (
            message
            + " Debian's main archive is not enabled in APT sources: add a"
            " Debian main repository (for example deb.debian.org/debian with"
            " the host's release suite) and retry."
        )
    if _apt_lists_state() == "absent":
        return (
            message
            + " APT package lists are absent on this host: refresh the repository"
            " metadata (apt-get update) and retry."
        )
    pinned = _apt_pinned_packages(unlisted)
    if pinned:
        hint = (
            " (Linux Mint ships /etc/apt/preferences.d/nosnap.pref for snapd)"
            if "snapd" in pinned
            else ""
        )
        return (
            message
            + " APT preferences pin these names below zero, so no version is"
            " eligible for installation: "
            + ", ".join(pinned)
            + hint
            + ". Remove or adjust the blocking preference file and retry."
        )
    return (
        message
        + " APT has no candidate for these names in the configured repositories:"
        " the package may live in a repository component that is not enabled"
        " (Debian: contrib) or require a third-party repository."
    )


def native_packages(packages: list[str], manager: str) -> None:
    """Preflight native package metadata before authentication or transaction locks.

    Manager-reported labels are canonicalized before the ISA gate: optimized
    repositories report microarchitecture levels (CachyOS x86_64_v3/v4 sync
    databases, APT's Architecture-Variant field) that are native x86_64, not
    foreign ISAs. Candidate listings may include foreign-ISA siblings of
    multilib/multiarch same-name packages the manager never selects for a
    bare name, so those require one native or arch-independent candidate;
    an explicit foreign-suffix request is refused by the suffix check below
    (the x86-32 multilib requests are the documented exception handled
    further down).

    pacman's sync databases never cover the AUR: a target pacman cannot see is
    an AUR-only candidate on the pacman-driven arch family (SteamOS-family
    hosts have no AUR route), verified through _aur_candidate instead.

    The cache-only queries cannot see a repository the calling script added
    moments ago: nothing has downloaded its metadata yet, so dnf reports no
    candidate and zypper fails outright although the package is available for
    the host. Those backends get one metadata-fetching retry before any
    refusal: it stays read-only and unprivileged (dnf repoquery / zypper info
    under the invoking user, no transaction lock, no authentication), matches
    the install path's own key-trust policy (--assumeyes mirrors `dnf -y`),
    and the ISA gate below still judges the labels the refreshed metadata
    reports — a genuinely missing package or a foreign-ISA one is refused
    exactly as before, nothing presumes the host ISA.

    dnf also resolves virtual Provides the way its install command does: a
    name the repositories no longer carry as a package (Fedora 45 dropped
    the wget name; wget1-wget and wget2-wget provide it) still installs, so
    an empty name listing falls back to one unprivileged
    `repoquery --whatprovides` and the providers' own architecture labels
    are judged by the same gate. A name nothing provides is still refused.

    rpm arch-qualified names (name.i686) are rpm's own explicit-multilib
    syntax, and the dnf backend honors x86-32-qualified names on x86_64
    hosts: the manager resolves and installs the 32-bit sibling from the
    same repositories without any configuration (unlike apt's i386, which
    needs dpkg --add-architecture first), so the gate requires the
    requested label among the candidates instead of a native one — a name
    with no 32-bit build is still refused. Qualified requests naming a
    foreign ISA (foo.aarch64 on x86_64) and the bare-name foreign-sibling
    rule keep the policy refusal.

    apt's multiarch syntax (name:i386) is the same explicit-multilib
    request once the calling script enabled the 32-bit architecture: on
    x86_64 hosts the candidate listing and the simulated plan must accept
    the i386 build the manager selects, while aarch64 hosts and non-x86
    suffixes keep the policy refusal. APT's own plan may also include i386
    packages as dependencies or recommendations of a bare native name (for
    example Ubuntu's NVIDIA driver recommending the 32-bit userspace
    libraries on a multiarch-enabled host); those are part of apt's
    resolution on x86_64 and are accepted by the same rule.

    APT has no unprivileged metadata fetch, so the candidate listing itself
    never refuses an invisible name: absence from the listing (apt 2.x exits
    silently, apt 3.x reports "No packages found") defers to the simulated
    installation plan, which names the unresolvable target with apt's own
    words — the same verdict the install command would produce — and the
    refusal gains an actionable cause note (no package lists at all, a
    repository component such as Debian's contrib that is not enabled, a
    Debian host whose sources omit the base archive, or a negative APT
    preference pin that keeps an available package ineligible, as Linux Mint
    does for snapd).

    Exit-code contract for the install path's metadata-recovery wrappers
    (packages.bash): policy refusals (package options, explicit foreign-ISA
    requests, unsupported backends — refusals fresh metadata can never cure)
    exit 2; availability refusals (not found, unreadable metadata) exit 1,
    the only code that earns a privileged metadata refresh before the
    preflight is judged again.
    """
    arch = host()
    # Explicit arch-qualified requests (rpm name.i686 on dnf, apt name:i386)
    # skip the bare-name native rule here and are judged by metadata
    # availability in the listing stage below; this mapping carries each
    # request's label to its gate call.
    qualified_reqs: dict[str, str] = {}
    for package in packages:
        if package.startswith("-"):
            raise _PolicyRefusal("Package options are not package names")
        qualified = None
        if manager == "dnf":
            qualified = _rpm_qualified_arch(package)
        elif manager == "apt":
            qualified = _apt_qualified_arch(package)
        if qualified is not None and _arch_installable(qualified, arch.value):
            qualified_reqs[package] = qualified
        if ":" in package and package not in qualified_reqs:
            try:
                require_native(
                    [canonical_package_architecture(package.rsplit(":", 1)[1])], arch.value
                )
            except ArchitectureError as error:
                raise _PolicyRefusal(str(error)) from error
        if package not in qualified_reqs:
            try:
                require_native(asset_architectures(package) or [arch.value], arch.value)
            except ArchitectureError as error:
                raise _PolicyRefusal(str(error)) from error
    if manager == "apt":
        unlisted: list[str] = []
        for package in packages:
            try:
                candidate = subprocess.run(
                    ["apt-cache", "show", "--no-all-versions", package],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env={**os.environ, "LC_ALL": "C"},
                ).stdout
            except subprocess.CalledProcessError:
                # The listing stage only classifies what the cache carries:
                # apt 2.x exits 0 silently and apt 3.x reports "No packages
                # found" for the same absent name. Defer both to the
                # simulated plan below, which carries apt's own reason.
                unlisted.append(package)
                continue
            fields = [
                line.split(":", 1)[1].strip()
                for line in candidate.splitlines()
                if line.startswith("Architecture:")
            ]
            if not fields:
                # Nothing is listed for the bare name: the package is absent
                # from the enabled repositories or purely provided by another
                # package. APT's simulated plan is the authority for both —
                # it either refuses the unresolvable target exactly as the
                # install command would, or selects the provider, whose
                # architecture the plan gate judges like any other payload.
                unlisted.append(package)
                continue
            _require_native_candidate(
                package, fields, arch.value, qualified_reqs.get(package)
            )
        try:
            apt_plan(packages)
        except _AptPlanDiagnostic as error:
            refusal = _apt_unavailable_note(error, unlisted)
            # A plan curable only by dpkg's i386 architecture carries a
            # machine-readable marker for the metadata-recovery wrapper, which
            # may enable the architecture (the one cure apt's refreshed
            # metadata can never provide) before judging the preflight again.
            # Every other refusal keeps its exact wording.
            # A Debian host whose configured sources cannot see the base
            # archive is curable by adding it; the metadata-recovery wrapper
            # restores the base suites and refreshes before judging again.
            # Base recovery wins over the i386 marker: without the archive
            # that carries the package, enabling the architecture resolves
            # nothing.
            if unlisted and _debian_base_repository_absent():
                refusal = "repository-disabled:debian-base " + refusal
            elif _apt_plan_missing_foreign_i386(str(error)):
                refusal = "foreign-architecture-required:i386 " + refusal
            raise ArchitectureError(refusal) from error
    elif manager in {"dnf", "zypper", "pacman", "eopkg"}:
        commands = {
            # dnf5 concatenates the queryformat output of all matching
            # candidates without a separator; the trailing newline keeps one
            # label per candidate line on dnf4 and dnf5 alike.
            "dnf": ["dnf", "--cacheonly", "repoquery", "--qf", "%{arch}\n"],
            "zypper": ["zypper", "--no-refresh", "info"],
            "pacman": ["pacman", "-Si"],
            "eopkg": ["eopkg", "info"],
        }
        # Metadata-fetching retries for the cache-only backends above; the
        # remaining managers (pacman, eopkg) keep their plain refusal paths.
        fetches = {
            "dnf": ["dnf", "--assumeyes", "repoquery", "--qf", "%{arch}\n"],
            "zypper": ["zypper", "--non-interactive", "info"],
        }
        # Virtual-provides resolution mirroring the install command, which
        # selects a provider for a bare name (Fedora 45: wget exists only as
        # wget1-wget/wget2-wget's provide). zypper has no non-interactive
        # provides query that reports the provider's architecture, so it
        # keeps the name-only listing. The queried name is appended after
        # this base command, so --whatprovides stays last: dnf5 reads the
        # capability from the argument that directly follows it.
        provides = {
            "dnf": [
                "dnf", "--assumeyes", "repoquery",
                "--qf", "%{arch}\n", "--whatprovides",
            ],
        }
        for package in packages:
            result = ""
            try:
                result = subprocess.run(
                    [*commands[manager], package],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env={**os.environ, "LC_ALL": "C"},
                ).stdout
            except subprocess.CalledProcessError as error:
                if manager == "pacman":
                    # A target missing from pacman's sync databases either
                    # lives in the disabled multilib repository — a
                    # machine-readable marker lets the metadata-recovery
                    # wrapper enable it (the one cure pacman's refreshed
                    # metadata can never provide) — or is an AUR-only
                    # candidate on the pacman-driven hosts whose pkg_install
                    # routes it to a paru/pamac build: verify that AUR
                    # existence and PKGBUILD ISA before the helper runs.
                    if _multilib_plan_disabled(package):
                        raise ArchitectureError(
                            "repository-disabled:multilib "
                            f"{package} is published in Arch's multilib "
                            "repository, which is not enabled on this host"
                        )
                    _aur_candidate(package, arch.value)
                    continue
                if manager not in fetches:
                    raise ArchitectureError(
                        f"Could not fetch package metadata for {package}: "
                        + _tool_diagnostics(error)
                    ) from error
                result = _fetch_metadata(fetches[manager], package)
            if not result.strip() and manager in fetches:
                result = _fetch_metadata(fetches[manager], package)
            if not result.strip() and manager in provides:
                # The install command resolves a virtual provide, so the
                # preflight must judge the providers' metadata instead of
                # refusing a name the transaction would resolve. The gate
                # below still judges the providers' own arch labels: a name
                # nothing provides, or one provided only for a foreign ISA,
                # is refused exactly as before.
                result = _fetch_metadata(provides[manager], package)
            if not result.strip():
                raise ArchitectureError(f"No available package metadata for {package}")
            if manager == "eopkg" and "not found in binary repositories" in result:
                # eopkg reports absent packages with exit 0; its not-found
                # line is the availability verdict, not malformed metadata.
                raise ArchitectureError(
                    f"{package} is not available from the eopkg repositories"
                )
            if manager == "dnf":
                values = result.splitlines()
            else:
                # zypper prints "Arch : x86_64", eopkg folds extra fields
                # into "Architecture : x86_64, Installed Size: ..., Package
                # Size: ..." — the label ends at the first comma, and the
                # leading word is "arch" for both spellings.
                values = [
                    line.split(":", 1)[1].split(",", 1)[0].strip()
                    for line in result.splitlines()
                    if line.strip().lower().startswith("arch") and ":" in line
                ]
            if not values:
                raise ArchitectureError(
                    f"Architecture metadata unavailable for {package}; use an inspected source-build route"
                )
            _require_native_candidate(
                package, values, arch.value, qualified_reqs.get(package)
            )
    else:
        raise _PolicyRefusal("Unsupported package preflight backend")


def _fetch_metadata(command: list[str], package: str) -> str:
    """Run one metadata-fetching retry command for a cold-cache package listing.

    Read-only and unprivileged: dnf repoquery / zypper info under the invoking
    user only populate the user metadata cache, never install anything and
    never touch a native transaction lock or credential. Failures are
    ArchitectureErrors with the package named, so the preflight stays
    fail-closed and the refusal stays legible.
    """
    try:
        return subprocess.run(
            [*command, package],
            check=True,
            capture_output=True,
            text=True,
            timeout=_METADATA_FETCH_TIMEOUT,
            env={**os.environ, "LC_ALL": "C"},
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise ArchitectureError(
            f"Could not fetch package metadata for {package}: "
            + _tool_diagnostics(error)
        ) from error


def _require_native_candidate(
    package: str,
    values: Iterable[str],
    host_arch: str,
    explicit_arch: str | None = None,
) -> None:
    """Require one native or arch-independent candidate in manager metadata.

    Candidate listings (apt-cache show, pacman -Si, dnf repoquery) include
    foreign-ISA siblings of multilib/multiarch same-name packages that the
    manager never selects for a bare name; explicit foreign requests are
    refused by native_packages' suffix check. Labels go through the ISA
    authority: manager aliases (amd64) and microarchitecture levels
    (canonical_package_architecture) both count as native x86_64 evidence.

    An rpm arch-qualified request (explicit_arch set) instead requires the
    requested label itself among the candidates: the manager installs the
    exact build asked for, so the requested label's availability is the
    verdict — an arch-independent request (noarch) still follows the native
    rule.
    """
    host = normalize(host_arch).value
    candidates: set[str] = set()
    for value in values:
        value = value.strip()
        if not value or value in {"all", "any", "noarch"}:
            continue
        token = canonical_package_architecture(value)
        try:
            candidates.add(normalize(token).value)
        except ArchitectureError:
            candidates.add(token)
    if (
        explicit_arch is not None
        and explicit_arch != host
        and explicit_arch not in {"noarch"}
    ):
        # Non-host rpm multilib request: the manager installs the exact
        # build asked for, so that label's availability is the verdict.
        if explicit_arch not in candidates:
            raise ArchitectureError(
                f"No {explicit_arch} candidate for {package}: host={host}, "
                f"available={', '.join(sorted(candidates)) or 'none'}"
            )
        return
    if not candidates or host in candidates:
        return
    raise ArchitectureError(
        f"No native candidate for {package}: host={host}, "
        f"available={', '.join(sorted(candidates))}"
    )


def snap_packages(packages: list[str]) -> None:
    """Read snapd's host-specific stable candidates before authentication.

    Reuse the catalog's local read-only API. An absent daemon must be configured
    separately; do not bootstrap it before knowing the requested apps exist.
    """
    from app.snap_catalog import _request

    system = _request("/v2/system-info")
    if not isinstance(system, dict):
        raise ArchitectureError("Snap daemon architecture metadata is unavailable")
    require_native([system.get("architecture", "")])
    for package in packages:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", package):
            raise ArchitectureError(
                "Expected a Snap Store package name without options"
            )
        candidates = _request("/v2/find", {"name": package})
        matches = (
            [
                item
                for item in candidates
                if isinstance(item, dict) and item.get("name") == package
            ]
            if isinstance(candidates, list)
            else []
        )
        if len(matches) != 1:
            raise ArchitectureError(
                f"No unique native Snap Store candidate for {package}"
            )
        candidate = matches[0]
        if candidate.get("architecture") is not None:
            require_native([candidate["architecture"]])
        channels = candidate.get("channels")
        stable = channels.get("latest/stable") if isinstance(channels, dict) else None
        if (
            not isinstance(stable, dict)
            or not stable.get("revision")
            or not stable.get("version")
        ):
            raise ArchitectureError(
                f"No native latest/stable Snap channel for {package}"
            )
        if stable.get("architecture") is not None:
            require_native([stable["architecture"]])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    labels = sub.add_parser("label")
    labels.add_argument(
        "system", choices=["host", "deb", "rpm", "rust", "vendor", "flatpak"]
    )
    scripts = sub.add_parser("script")
    scripts.add_argument("path")
    hook = sub.add_parser("hook")
    hook.add_argument("script_dir")
    hook.add_argument("cache_dir")
    hook.add_argument("relative_path")
    files = sub.add_parser("files")
    files.add_argument(
        "--content-kind",
        choices=["native", "data", "source", "guest"],
        default="native",
    )
    files.add_argument("paths", nargs="+")
    tree = sub.add_parser("tree")
    tree.add_argument("--content-kind", choices=["source"], default="source")
    tree.add_argument("path")
    releases = sub.add_parser("release")
    releases.add_argument(
        "--kind",
        choices=["deb", "rpm", "arch", "appimage", "eopkg", "tar", "zip"],
        required=True,
    )
    releases.add_argument("--pattern", default="*")
    releases.add_argument("path")
    packages = sub.add_parser("packages")
    packages.add_argument("manager")
    packages.add_argument("names", nargs="+")
    snap = sub.add_parser("snap")
    snap.add_argument("names", nargs="+")
    flatpak = sub.add_parser("flatpak")
    flatpak.add_argument("remote")
    flatpak.add_argument("scope", choices=["user", "system"])
    flatpak.add_argument("refs", nargs="+")
    extensions = sub.add_parser("extension")
    extensions.add_argument("app")
    extensions.add_argument("extension")
    args = parser.parse_args(argv)
    try:
        host()  # Reject unsupported hosts for every entry point, including data.
        if args.command == "label":
            print(label(args.system))
        elif args.command == "script":
            require_script_path(args.path)
        elif args.command == "hook":
            path = resolve_hook_path(
                args.script_dir, args.relative_path, args.cache_dir
            )
            require_script_path(path)
            print(path)
        elif args.command == "files":
            validate_files(args.paths, content_kind=args.content_kind)
            deb_files = [
                str(Path(path).resolve())
                for path in args.paths
                if path.lower().endswith(".deb")
            ]
            if deb_files:
                apt_plan(deb_files)
        elif args.command == "tree":
            validate_tree(args.path, content_kind=args.content_kind)
        elif args.command == "release":
            release = json.loads(Path(args.path).read_text())
            suffixes = {
                "deb": (".deb",),
                "rpm": (".rpm",),
                "arch": (".pkg.tar.zst",),
                "appimage": (".appimage",),
                "eopkg": (".eopkg",),
                "tar": (".tar.gz", ".tar.xz"),
                "zip": (".zip",),
            }
            asset = select_asset(
                release.get("assets", []),
                pattern=args.pattern,
                formats=(suffixes[args.kind],),
            )
            url = asset.get("browser_download_url", "")
            if (
                not isinstance(url, str)
                or not url.startswith("https://")
                or "\n" in url
            ):
                raise ArchitectureError("Release asset has no valid HTTPS download URL")
            print(url)
        elif args.command == "packages":
            native_packages(args.names, args.manager)
        elif args.command == "snap":
            snap_packages(args.names)
        elif args.command == "flatpak":
            print("\n".join(resolve_refs(args.refs, args.remote, "--" + args.scope)))
        elif args.command == "extension":
            scope, remote, refs = extension_plan(args.app, args.extension)
            print("\n".join([scope.removeprefix("--"), remote, *refs]))
    except (
        ArchitectureError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ) as error:
        if isinstance(error, _ExtensionSkip):
            print(f"Architecture preflight skipped: {error}", file=sys.stderr)
            return 3
        print(f"Architecture preflight refused: {error}", file=sys.stderr)
        # Policy refusals carry their own exit code so the install path's
        # metadata-recovery wrappers never authenticate for a request that
        # fresh metadata cannot cure.
        return 2 if isinstance(error, _PolicyRefusal) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

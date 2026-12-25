"""Protect container runtimes while other containers still depend on them.

LinuxToys records package installs in the action registry, so reverting a
feature that installed ``distrobox``, ``podman`` or a Docker runtime would
request their removal even when the user has containers of their own. Removal
of those packages is skipped whenever the matching runtime still holds
containers.
"""

from __future__ import annotations

import shutil
import subprocess

_PROBE_TIMEOUT = 10


def _run_lines(argv):
    """Run a probe command and return stripped stdout lines, or None."""
    if not shutil.which(argv[0]):
        return None
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
            check=False,
            timeout=_PROBE_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _runtime_container_names(runtime):
    """Names of containers known to one container runtime (rootless + root)."""
    if not shutil.which(runtime):
        return set()
    names = set(_run_lines([runtime, "ps", "-a", "--format", "{{.Names}}"]) or ())
    if not names and shutil.which("sudo"):
        names.update(
            _run_lines(
                ["sudo", "-n", runtime, "ps", "-a", "--format", "{{.Names}}"]
            )
            or ()
        )
    return names


def _distrobox_container_names():
    """Names of Distrobox containers across both supported backends."""
    names = set()
    for runtime in ("podman", "docker"):
        names.update(
            _run_lines(
                [
                    runtime,
                    "ps",
                    "-a",
                    "--filter",
                    "label=manager=distrobox",
                    "--format",
                    "{{.Names}}",
                ]
            )
            or ()
        )
    if names:
        return names

    # Fallback for hosts where the runtime query is not accessible: parse the
    # Distrobox listing itself (``ID | NAME | STATUS | IMAGE`` rows).
    listing = _run_lines(["distrobox", "list", "--no-color"]) or _run_lines(
        ["distrobox", "list"]
    )
    for line in listing or ():
        fields = [field.strip() for field in line.split("|")]
        if len(fields) < 2 or not fields[1] or fields[1] == "NAME":
            continue
        names.add(fields[1])
    return names


def _package_family(package):
    """Map a native package name onto its container runtime family."""
    name = str(package or "").strip().casefold()
    if not name:
        return None
    if name == "distrobox" or name.startswith("distrobox-"):
        return "distrobox"
    if name == "podman" or name.startswith(("podman-", "podman.")):
        return "podman"
    if name in ("docker", "containerd", "containerd.io") or name.startswith(
        ("docker-", "docker.")
    ):
        return "docker"
    return None


def runtimes_in_use(excluded_containers=()):
    """Return which container runtimes currently have user containers.

    ``excluded_containers`` names containers that the same reversal will
    delete (for example a Distrobox container created by the feature being
    removed), so they do not keep their runtime in use.
    """
    excluded = {
        str(name).strip()
        for name in (excluded_containers or ())
        if str(name or "").strip()
    }
    podman_names = _runtime_container_names("podman") - excluded
    docker_names = _runtime_container_names("docker") - excluded
    distrobox_names = _distrobox_container_names() - excluded
    return {
        "distrobox": bool(distrobox_names),
        # Distrobox containers sit on top of one of these runtimes, so an
        # active Distrobox container blocks both while its backend is unknown.
        "podman": bool(podman_names) or bool(distrobox_names),
        "docker": bool(docker_names) or bool(distrobox_names),
    }


def filter_removable_packages(packages, excluded_containers=()):
    """Drop container-runtime packages that are still in use by containers."""
    usage = None
    result = []
    for package in packages:
        family = _package_family(package)
        if family is not None:
            if usage is None:
                usage = runtimes_in_use(excluded_containers)
            if usage.get(family):
                continue
        result.append(package)
    return result

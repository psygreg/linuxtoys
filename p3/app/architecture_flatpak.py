"""Resolve native Flatpak refs and installed-app runtime extensions read-only."""

from __future__ import annotations

import configparser
import re
import subprocess

from .architecture import ArchitectureError, host, normalize


def _query(*args: str) -> str:
    try:
        return subprocess.run(
            ["flatpak", *args], check=True, capture_output=True, text=True, timeout=30
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise ArchitectureError(
            "Flatpak ref is unavailable; configure the remote and install the native target app first"
        ) from error


def validate_ref(ref: str) -> str:
    """Check a fully resolved ref, rejecting foreign/unknown ISA and ambiguity."""
    parts = ref.split("/")
    if len(parts) == 4 and parts[0] in {"app", "runtime"}:
        parts = parts[1:]
    if len(parts) != 3 or not all(re.fullmatch(r"[A-Za-z0-9._+-]+", p) for p in parts):
        raise ArchitectureError(f"Invalid/unresolved Flatpak ref: {ref!r}")
    if normalize(parts[1]) != host():
        raise ArchitectureError(f"Foreign Flatpak architecture in {ref}")
    return "/".join(parts)


# Foreign ISA hints must not be mistaken for a two-part request's branch.
# Mirrors the tokens architecture.normalize deliberately refuses to normalize.
_FOREIGN_FLATPAK_ARCHES = frozenset(
    {
        "i386",
        "i486",
        "i586",
        "i686",
        "ia32",
        "x86",
        "armv7l",
        "armv7",
        "armhf",
        "armv6l",
        "armv6",
        "armel",
        "arm32",
        "arm",
        "riscv64",
        "ppc64le",
        "ppc64el",
        "ppc64",
        "s390x",
        "loongarch64",
    }
)


def _is_oci_remote(remote: str, scope: str) -> bool:
    """Whether `remote` publishes an OCI (container) Flatpak repository."""
    listing = _query("remotes", scope, "--columns=name,url")
    for line in listing.splitlines():
        fields = [field.strip() for field in line.split("\t")]
        if (
            len(fields) >= 2
            and fields[0] == remote
            and fields[1].lower().startswith("oci+")
        ):
            return True
    return False


def _resolve_oci_ref(request: str, remote: str, scope: str) -> str:
    """Resolve one ref from an OCI remote's remote-ls listing.

    OCI remotes make ``flatpak remote-info`` fail (HTTP 401), while
    ``flatpak remote-ls`` still enumerates their applications and runtimes.
    """
    query = request.strip()
    if query.startswith("app/"):
        query = query[4:]
    elif query.startswith("runtime/"):
        query = query[8:]
    parts = query.split("/")
    if not 1 <= len(parts) <= 3:
        raise ArchitectureError(f"Invalid Flatpak ref request: {request!r}")
    name = parts[0].strip()
    if not name:
        raise ArchitectureError(f"Invalid Flatpak ref request: {request!r}")

    native = host()
    wanted_arch: str | None = None
    wanted_branch: str | None = None
    if len(parts) == 3:
        arch, branch = parts[1].strip(), parts[2].strip()
        if arch:
            try:
                wanted_arch = normalize(arch).value
            except ArchitectureError as error:
                raise ArchitectureError(f"Foreign Flatpak request: {request}") from error
            if wanted_arch != native.value:
                raise ArchitectureError(f"Foreign Flatpak request: {request}")
        else:
            wanted_arch = native.value
        wanted_branch = branch or None
    elif len(parts) == 2:
        qualifier = parts[1].strip()
        if qualifier:
            if qualifier.lower() in _FOREIGN_FLATPAK_ARCHES:
                raise ArchitectureError(f"Foreign Flatpak request: {request}")
            try:
                wanted_arch = normalize(qualifier).value
            except ArchitectureError:
                wanted_branch = qualifier
            else:
                if wanted_arch != native.value:
                    raise ArchitectureError(f"Foreign Flatpak request: {request}")

    listing = _query(
        "remote-ls", scope, "--columns=application,arch,branch,ref", remote
    )
    matches: dict[str, str] = {}
    for line in listing.splitlines():
        fields = [field.strip() for field in line.split("\t")]
        if len(fields) != 4 or not all(fields) or fields[0] != name:
            continue
        _, arch, branch, ref = fields
        try:
            listed_arch = normalize(arch)
        except ArchitectureError:
            # Remote listings expose other ISAs; they are never native candidates.
            continue
        if listed_arch != native:
            continue
        if wanted_arch is not None and listed_arch.value != wanted_arch:
            continue
        if wanted_branch is not None and branch != wanted_branch:
            continue
        matches.setdefault(validate_ref(ref), branch)

    if not matches:
        raise ArchitectureError(f"No Flatpak ref for {request!r} on {remote}")
    if len(matches) == 1:
        return next(iter(matches))
    stable = [ref for ref, branch in matches.items() if branch == "stable"]
    if len(stable) == 1:
        return stable[0]
    raise ArchitectureError(
        f"Ambiguous Flatpak ref for {request!r} on {remote}: "
        + ", ".join(sorted(matches))
    )


def resolve_refs(requests: list[str], remote: str, scope: str) -> list[str]:
    """Resolve the entire batch without bootstrapping remotes or installing apps."""
    native = host().value
    refs = []
    oci_remote: bool | None = None
    for request in requests:
        # Ref architecture, if supplied, must already agree with the host.
        parts = request.split("/")
        if len(parts) == 3 and parts[1] and normalize(parts[1]) != host():
            raise ArchitectureError(f"Foreign Flatpak request: {request}")
        if oci_remote is None:
            oci_remote = _is_oci_remote(remote, scope)
        if oci_remote:
            ref = _resolve_oci_ref(request, remote, scope)
        else:
            ref = _query(
                "remote-info", scope, f"--arch={native}", "--show-ref", remote, request
            )
        refs.append(validate_ref(ref))
    return refs


class _ExtensionSkip(ArchitectureError):
    """A runtime extension no installed Flatpak host can ever attach to.

    Overlay extensions such as MangoHud or gamescope are per-host: they only
    take effect for Flatpak apps running under a runtime that declares them,
    so a missing host makes the overlay unusable while the native tools keep
    working. The install path treats this as a skip instead of a failure.
    """


def _extension_branches(metadata_text: str, extension: str) -> list[str] | None:
    """Branches an installed runtime's metadata declares for `extension`."""
    metadata = configparser.ConfigParser(interpolation=None, strict=True)
    try:
        metadata.read_string(metadata_text)
    except configparser.Error as error:
        raise ArchitectureError("Invalid installed runtime metadata") from error
    sections = [
        section
        for section in metadata.sections()
        if section.startswith("Extension ")
        and (extension == section[10:] or extension.startswith(section[10:] + "."))
    ]
    if not sections:
        return None
    section = metadata[max(sections, key=len)]
    versions = section.get("versions") or section.get("version")
    if not versions:
        raise ArchitectureError(f"Runtime does not declare a branch for {extension}")
    return sorted(set(value.strip() for value in versions.split(";") if value.strip()))


def _resolve_extension(
    scope: str, runtime: str, extension: str, branches: list[str]
) -> tuple[str, str, list[str]]:
    """Resolve `extension` against the runtime's own origin remote and scope."""
    requests = [f"{extension}/{host().value}/{branch}" for branch in branches]
    remote = _query("info", scope, "--show-origin", runtime)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", remote):
        raise ArchitectureError("Installed runtime has no unambiguous origin remote")
    return scope, remote, resolve_refs(requests, remote, scope)


def _installed_runtime_refs(scope: str) -> list[str]:
    """Installed host-arch runtime refs, newest stable branch first."""
    try:
        listing = _query("list", scope, "--runtime", "--columns=application,arch,branch")
    except ArchitectureError:
        return []
    refs = []
    for line in listing.splitlines():
        fields = [field.strip() for field in line.split("\t")]
        if len(fields) != 3 or not all(fields) or normalize(fields[1]) != host():
            continue
        refs.append(f"runtime/{fields[0]}/{fields[1]}/{fields[2]}")

    def branch_rank(ref: str) -> tuple[int, int, int, str]:
        branch = ref.rsplit("/", 1)[1]
        match = re.fullmatch(r"(\d{2})\.(\d{2})", branch)
        if match:
            return (0, -int(match[1]), -int(match[2]), ref)
        return (1, 0, 0, ref)

    return sorted(refs, key=branch_rank)


def extension_plan(app_id: str, extension: str) -> tuple[str, str, list[str]]:
    """Resolve extensions from installed app/runtime metadata, never fixed branches.

    GNOME/KDE runtime branches are not Freedesktop extension branches. Read the
    runtime's Extension section (including version/versions) instead of guessing.

    Overlay extensions are per-host: when the declared app is not installed,
    any other installed runtime that declares the extension is an equally
    valid host, resolved from that runtime's own branch, origin remote and
    scope. Only when nothing installed can host the extension is the plan
    skipped (`_ExtensionSkip`), because the overlay could never take effect.
    """
    validate_name = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2,}")
    if not validate_name.fullmatch(app_id) or not validate_name.fullmatch(extension):
        raise ArchitectureError("Expected an application ID and extension ID")
    # The declared app's own runtime is the authoritative host.
    for scope in ("--user", "--system"):
        try:
            runtime = validate_ref(_query("info", scope, "--show-runtime", app_id))
        except ArchitectureError:
            continue
        branches = _extension_branches(
            _query("info", scope, "--show-metadata", runtime), extension
        )
        if branches is None:
            raise ArchitectureError(
                f"Runtime {runtime} does not declare extension {extension}"
            )
        return _resolve_extension(scope, runtime, extension, branches)
    # No declared app: exceptional fallback for overlay extensions. Any
    # installed runtime declaring the extension can host it, so MangoHud or
    # gamescope overlays also work for MangoJuice/Lutris/Heroic flatpaks
    # without the flatpak Steam.
    failure: ArchitectureError | None = None
    for scope in ("--user", "--system"):
        for runtime in _installed_runtime_refs(scope):
            try:
                branches = _extension_branches(
                    _query("info", scope, "--show-metadata", runtime), extension
                )
            except ArchitectureError as error:
                # An unreadable deployment is not a host; try the next one.
                failure = failure or error
                continue
            if branches is None:
                continue
            try:
                return _resolve_extension(scope, runtime, extension, branches)
            except ArchitectureError as error:
                failure = failure or error
    if failure is not None:
        raise failure
    raise _ExtensionSkip(
        f"No installed Flatpak application or runtime hosts {extension}"
    )


def extension_refs(app_id: str, extension: str) -> list[str]:
    """Return exact refs for callers that do not install/record transactions."""
    return extension_plan(app_id, extension)[2]

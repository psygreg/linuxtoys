"""Git-backed history for LinuxToys-managed Nix files.

The generated Nix modules and the configuration files LinuxToys patches are
long-lived, continuously edited files. A one-shot ``.bak`` cannot represent
that history: it cannot tell an app change from a user edit, and discarding an
app change must not discard a user edit made after it.

This module keeps a dedicated Git repository in the user's state directory for
each configuration directory. The repository's working tree is a shadow copy
containing only the files LinuxToys tracks, so the user's own repository (or
lack of one) is never touched. Every write is preceded by a user-change sync
(committed separately) and followed by an app-change commit. Reverting an app
commit applies its reverse diff with a three-way merge that keeps user edits on
conflict, so a reverted install cannot remove later user modifications.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

SCHEMA = 1
_DEFAULT_STATE_ROOT = Path(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
) / "linuxtoys" / "nix" / "git"
STATE_ROOT = Path(
    os.environ.get("LINUXTOYS_NIX_GIT_HOME") or _DEFAULT_STATE_ROOT
).expanduser()
if not STATE_ROOT.is_absolute():
    STATE_ROOT = Path.cwd() / STATE_ROOT
STATE_ROOT = STATE_ROOT.resolve()
_REPO_DIR = STATE_ROOT / "repos"
_LOCK = threading.RLock()
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_APP_NAME = "LinuxToys"
_APP_EMAIL = "linuxtoys@localhost"

# Git is a host tool. LinuxToys' AppImage exports quick-sharun's library path,
# which makes a host git binary load the bundle's libraries and fail before it
# can run ("error while loading shared libraries"). Mirror _lt_host_exec in
# linuxtoys.bash for the child process: the shadow repository only stores text
# files, so none of the AppImage runtime environment is needed there.
_HOST_TOOL_ENV = (
    "APPDIR",
    "SHARUN_DIR",
    "ARGV0",
    "APPIMAGE",
    "APPIMAGE_EXTRACT_AND_RUN",
    "LD_LIBRARY_PATH",
    "LD_PRELOAD",
    "LD_AUDIT",
    "PYTHONHOME",
    "PYTHONPATH",
)


class GitHistoryError(ValueError):
    """A tracked Nix file history operation failed."""


class GitUnavailable(GitHistoryError):
    """Git or the history helper is unavailable."""


@dataclass
class Repository:
    key: str
    path: Path
    directory: Path
    work: Path

    @property
    def meta_path(self) -> Path:
        return self.path / "meta.json"


def _git() -> str:
    executable = shutil.which("git")
    if not executable:
        raise GitUnavailable("git is not installed")
    return executable


def _sanitize(value: str) -> str:
    return _CONTROL.sub(" ", str(value or "")).strip()


def _env() -> dict[str, str]:
    env = os.environ.copy()
    for key in _HOST_TOOL_ENV:
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env.setdefault("GIT_AUTHOR_NAME", _APP_NAME)
    env.setdefault("GIT_AUTHOR_EMAIL", _APP_EMAIL)
    env.setdefault("GIT_COMMITTER_NAME", _APP_NAME)
    env.setdefault("GIT_COMMITTER_EMAIL", _APP_EMAIL)
    return env


def _run(
    arguments: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    command = [
        _git(),
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
        *arguments,
    ]
    child_env = env or _env()
    child_env["GIT_PAGER"] = "cat"
    child_env["GIT_EDITOR"] = "true"
    result = subprocess.run(
        command,
        cwd=os.fspath(cwd) if cwd is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=child_env,
        check=False,
    )
    if check and result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitHistoryError(
            detail or f"git {' '.join(arguments)} exited with {result.returncode}"
        )
    return result


def _user_identity() -> tuple[str, str]:
    name = email = ""
    for key in ("user.name", "user.email"):
        result = _run(["config", "--global", "--get", key], check=False)
        if result.returncode == 0:
            value = result.stdout.decode("utf-8", errors="replace").strip()
            if key == "user.name":
                name = value
            else:
                email = value
    return (name or "User", email or "user@localhost")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=os.fspath(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
        temporary = ""
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise GitHistoryError(f"Could not read {path}: {error}") from error


def _relative(directory: Path, target: Path) -> str:
    try:
        return Path(target).resolve().relative_to(directory.resolve()).as_posix()
    except (OSError, ValueError):
        raise GitHistoryError(
            f"{target} is outside the tracked Nix configuration directory {directory}"
        ) from None


def _repo_key(directory: Path) -> str:
    return hashlib.sha256(os.fspath(directory).encode("utf-8")).hexdigest()


def _load_repository(path: Path) -> Repository:
    meta_path = path / "meta.json"
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, UnicodeError) as error:
        raise GitHistoryError(f"Could not read Nix history metadata: {error}") from error
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise GitHistoryError("Unsupported Nix history format")
    directory = Path(str(payload.get("directory") or "")).expanduser()
    if not directory.is_absolute():
        raise GitHistoryError("Invalid Nix history directory")
    return Repository(
        key=str(payload.get("key") or path.name),
        path=path,
        directory=directory,
        work=path / "work",
    )


def _ensure_initialized(repository: Repository) -> None:
    work = repository.work
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    if _run(["rev-parse", "--git-dir"], cwd=work, check=False).returncode != 0:
        _run(["init", "--quiet", os.fspath(work)], check=True)
        _run(["config", "user.name", _APP_NAME], cwd=work)
        _run(["config", "user.email", _APP_EMAIL], cwd=work)
        _run(["config", "commit.gpgsign", "false"], cwd=work)
    if _run(["rev-parse", "--verify", "HEAD"], cwd=work, check=False).returncode != 0:
        _run(
            [
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                "linuxtoys: initialize Nix history",
            ],
            cwd=work,
        )


def repository_for(target: str | Path) -> Repository:
    """Return the repository responsible for *target* (creating it if needed)."""
    value = Path(target).expanduser()
    try:
        parent = value.resolve().parent
    except OSError:
        parent = value.absolute().parent
    key = _repo_key(parent)
    path = _REPO_DIR / key
    if (path / "meta.json").is_file():
        repository = _load_repository(path)
        if repository.directory.resolve() != parent.resolve():
            raise GitHistoryError("Nix history repository mismatch")
        _ensure_initialized(repository)
        return repository
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    work = path / "work"
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    repository = Repository(key=key, path=path, directory=parent, work=work)
    _atomic_write(
        repository.meta_path,
        json.dumps(
            {
                "schema": SCHEMA,
                "key": key,
                "directory": os.fspath(parent),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8"),
    )
    _ensure_initialized(repository)
    return repository


def _lock_path(repository: Repository) -> Path:
    return repository.path / "lock"


class _FileLock:
    def __init__(self, repository: Repository):
        self.repository = repository
        self.handle = None

    def __enter__(self):
        _LOCK.acquire()
        try:
            import fcntl

            self.handle = open(_lock_path(self.repository), "a+")
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        except OSError as error:
            if self.handle is not None:
                self.handle.close()
                self.handle = None
            _LOCK.release()
            raise GitHistoryError(f"Could not lock the Nix history: {error}") from error
        return self

    def __exit__(self, _type, _value, _traceback):
        if self.handle is not None:
            try:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self.handle.close()
            self.handle = None
        _LOCK.release()
        return False


def _tracked(work: Path) -> set[str]:
    result = _run(["ls-files", "-z"], cwd=work, check=False)
    if result.returncode != 0:
        return set()
    return {
        item.decode("utf-8", errors="replace")
        for item in result.stdout.split(b"\0")
        if item
    }


def _shadow_path(repository: Repository, relative: str) -> Path:
    candidate = repository.work / relative
    try:
        candidate.resolve().relative_to(repository.work.resolve())
    except (OSError, ValueError):
        raise GitHistoryError("Invalid tracked Nix file path") from None
    return candidate


def _sync_path(repository: Repository, relative: str) -> bool:
    live = repository.directory / relative
    shadow = _shadow_path(repository, relative)
    data = _read_optional(live)
    current = _read_optional(shadow)
    if data is None:
        if current is not None:
            shadow.unlink()
            return True
        return False
    if current == data:
        return False
    _atomic_write(shadow, data)
    return True


def _sync_all(repository: Repository, extra: str | None = None) -> bool:
    paths = _tracked(repository.work)
    if extra:
        paths.add(extra)
    changed = False
    for relative in sorted(paths):
        if _sync_path(repository, relative):
            changed = True
    return changed


def _stage(repository: Repository) -> bool:
    _run(["add", "-A", "--", "."], cwd=repository.work)
    return _run(["diff", "--cached", "--quiet"], cwd=repository.work, check=False).returncode != 0


def _commit(repository: Repository, message: str, *, user: bool) -> str:
    if not _stage(repository):
        return ""
    if user:
        name, email = _user_identity()
    else:
        name, email = _APP_NAME, _APP_EMAIL
    env = _env()
    env.update(
        {
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email,
        }
    )
    _run(
        ["commit", "--quiet", "--no-verify", "-m", _sanitize(message)],
        cwd=repository.work,
        env=env,
    )
    return _run(["rev-parse", "HEAD"], cwd=repository.work).stdout.decode().strip()


def prepare(target: str | Path, label: str = "") -> dict:
    """Commit live user modifications before an app write touches *target*."""
    repository = repository_for(target)
    relative = _relative(repository.directory, Path(target))
    with _FileLock(repository):
        _sync_all(repository, relative)
        message = (
            f"user: preserve Nix file changes before {_sanitize(label)}"
            if _sanitize(label)
            else "user: preserve Nix file changes"
        )
        commit = _commit(repository, message, user=True)
    return {"repo": os.fspath(repository.path), "commit": commit, "path": os.fspath(target)}


def record(target: str | Path, label: str = "", transaction: str = "") -> dict:
    """Commit one app-written Nix file as its own transaction commit."""
    repository = repository_for(target)
    relative = _relative(repository.directory, Path(target))
    with _FileLock(repository):
        _sync_path(repository, relative)
        message = (
            f"linuxtoys: {_sanitize(label)}: {relative}"
            if _sanitize(label)
            else f"linuxtoys: update {relative}"
        )
        transaction = _sanitize(transaction)
        if transaction:
            message += f" [tx:{transaction}]"
        commit = _commit(repository, message, user=False)
    return {"repo": os.fspath(repository.path), "commit": commit, "path": os.fspath(target)}


def _show(repository: Repository, revision: str, relative: str) -> bytes | None:
    result = _run(
        ["show", f"{revision}:{relative}"],
        cwd=repository.work,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _merge_reverse(current: bytes, commit: bytes, parent: bytes) -> bytes:
    """Apply the reverse of commit→parent to *current*, keeping user hunks."""
    with tempfile.TemporaryDirectory(prefix="linuxtoys-nix-merge-") as directory:
        root = Path(directory)
        ours = root / "ours"
        base = root / "base"
        other = root / "other"
        ours.write_bytes(current)
        base.write_bytes(commit)
        other.write_bytes(parent)
        result = _run(
            ["merge-file", "--ours", "-p", os.fspath(ours), os.fspath(base), os.fspath(other)],
            check=False,
        )
        if result.returncode in (0, 1) and result.stdout:
            return result.stdout
        return current


def _reverse_file(repository: Repository, revision: str, relative: str) -> bytes | None:
    parent = _show(repository, f"{revision}^", relative)
    committed = _show(repository, revision, relative)
    current = _read_optional(_shadow_path(repository, relative))
    if committed is None and parent is None:
        return current
    if committed is None:
        if parent is None:
            return current
        # The commit deleted the file. Restore it unless the user recreated or
        # changed it afterwards.
        if current is None:
            return parent
        if current == parent:
            return current
        return current
    if parent is None:
        # The commit added the file. Remove it only when it is untouched.
        if current is None:
            return None
        if current == committed:
            return None
        return current
    if current is None:
        # The user deleted the file; preserve that choice.
        return None
    if current == committed:
        return parent
    if current == parent:
        return current
    return _merge_reverse(current, committed, parent)


def _changed_paths(repository: Repository, revision: str) -> list[str]:
    result = _run(
        [
            "diff-tree",
            "--no-commit-id",
            "--name-status",
            "-r",
            "--no-renames",
            "-z",
            revision,
        ],
        cwd=repository.work,
    )
    fields = result.stdout.split(b"\0")
    paths: list[str] = []
    index = 0
    while index + 1 < len(fields):
        status = fields[index].decode("utf-8", errors="replace")
        path = fields[index + 1].decode("utf-8", errors="replace")
        index += 2
        if status and path:
            paths.append(path)
    return paths


def _manifest(repository: Repository, changes: dict[str, bytes | None]) -> dict:
    directory = Path(tempfile.mkdtemp(prefix="linuxtoys-nix-revert-"))
    entries = []
    for index, (relative, data) in enumerate(sorted(changes.items())):
        live = repository.directory / relative
        if data is None:
            entries.append({"path": os.fspath(live), "delete": True})
            continue
        content = directory / str(index)
        content.write_bytes(data)
        entries.append(
            {
                "path": os.fspath(live),
                "delete": False,
                "content_path": os.fspath(content),
            }
        )
    return {"tmpdir": os.fspath(directory), "changes": entries}


def revert(repository_path: str | Path, revision: str, label: str = "") -> dict:
    """Revert one app commit, preserving later user edits."""
    revision = str(revision or "").strip()
    if not revision:
        raise GitHistoryError("No commit was selected for reversion")
    repository = _load_repository(Path(repository_path).expanduser().resolve())
    with _FileLock(repository):
        # Capture any live edits first; they become a separate user commit and
        # are the "ours" side of the reverse merge.
        _sync_all(repository)
        _commit(repository, "user: preserve Nix file changes before revert", user=True)
        if (
            _run(
                ["cat-file", "-e", f"{revision}^{{commit}}"],
                cwd=repository.work,
                check=False,
            ).returncode
            != 0
        ):
            raise GitHistoryError("The selected Nix history commit no longer exists")
        if (
            _run(
                ["rev-parse", "--verify", f"{revision}^"],
                cwd=repository.work,
                check=False,
            ).returncode
            != 0
        ):
            raise GitHistoryError("The initial Nix history commit cannot be reverted")

        changes: dict[str, bytes | None] = {}
        for relative in _changed_paths(repository, revision):
            current = _read_optional(_shadow_path(repository, relative))
            result = _reverse_file(repository, revision, relative)
            if result != current:
                changes[relative] = result
                shadow = _shadow_path(repository, relative)
                if result is None:
                    if shadow.exists():
                        shadow.unlink()
                else:
                    _atomic_write(shadow, result)
        if not changes:
            return {"repo": os.fspath(repository.path), "commit": "", "tmpdir": "", "changes": []}
        _run(["add", "-A", "--", "."], cwd=repository.work)
        subject = _run(
            ["show", "-s", "--format=%s", revision], cwd=repository.work
        ).stdout.decode("utf-8", errors="replace").strip()
        message = f"linuxtoys: revert {revision[:12]} ({subject})"
        if _sanitize(label):
            message += f": {_sanitize(label)}"
        commit = _commit(repository, message, user=False)
        manifest = _manifest(repository, changes)
        manifest.update({"repo": os.fspath(repository.path), "commit": commit})
        return manifest


def transaction_commits(repository_path: str | Path, transaction: str) -> list[str]:
    """Return app commits recorded for one transaction, newest first."""
    value = _sanitize(transaction)
    if not value:
        return []
    repository = _load_repository(Path(repository_path).expanduser().resolve())
    with _FileLock(repository):
        result = _run(
            [
                "log",
                "--format=%H%x09%an%x09%s",
                "--fixed-strings",
                f"--grep=[tx:{value}]",
            ],
            cwd=repository.work,
            check=False,
        )
    commits = []
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        commit, author, subject = parts
        if author != _APP_NAME or subject.startswith("linuxtoys: revert"):
            continue
        commits.append(commit.strip())
    return commits


def log(target: str | Path, limit: int = 20) -> list[dict]:
    repository = repository_for(target)
    with _FileLock(repository):
        result = _run(
            [
                "log",
                f"--max-count={max(1, int(limit))}",
                "--format=%H%x09%an%x09%ae%x09%at%x09%s",
            ],
            cwd=repository.work,
        )
    entries = []
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t", 4)
        if len(parts) == 5:
            entries.append(
                {
                    "commit": parts[0],
                    "author": parts[1],
                    "email": parts[2],
                    "timestamp": int(parts[3] or 0),
                    "subject": parts[4],
                }
            )
    return entries


def status(target: str | Path) -> dict:
    repository = repository_for(target)
    relative = _relative(repository.directory, Path(target))
    with _FileLock(repository):
        _sync_all(repository, relative)
        result = _run(["status", "--porcelain", "--", "."], cwd=repository.work)
    return {
        "repo": os.fspath(repository.path),
        "directory": os.fspath(repository.directory),
        "dirty": bool(result.stdout.strip()),
        "status": result.stdout.decode("utf-8", errors="replace").splitlines(),
    }

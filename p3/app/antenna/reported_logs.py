"""Persistent duplicate-report guard for antenna submissions.

Antenna appends environment history (the transaction map, registry excerpts and
background AppStream job transcripts) below the current run's output before
posting a report. Those sections legitimately change between otherwise
identical runs, so this guard keeps only the current-run text: everything from
the first appended-history marker onward is ignored.

Reported logs are kept per script/feature together with their SHA-256
fingerprint and prior issue metadata. The store is reset when the application
version changes, because a report filed against an older build no longer
describes the current one.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from pathlib import Path
from typing import Any

from ..atomic_io import atomic_write_json

_CACHE_DIR = Path.home() / ".cache" / "linuxtoys" / "antenna"
_REPORTED_LOGS_FILE = _CACHE_DIR / "reported_logs.json"
_FINGERPRINT_VERSION = 1

# Markers antenna itself places above every appended history section. The
# current run's output always precedes them.
_HISTORY_MARKERS = (
    "=== TRANSMAP (Operations Log) ===",
    "=== RECENT REGISTRY (Last Script Executions) ===",
    "=== APPSTREAM JOB LOG:",
)

# Placeholder identities that cannot distinguish two different features.
_UNIDENTIFIED_FEATURES = {"", "unknown", "script", "none"}

_BLANK_RUNS = re.compile(r"\n{3,}")


def _fresh_store(version: str) -> dict[str, Any]:
    return {
        "version": str(version or ""),
        "fingerprint_version": _FINGERPRINT_VERSION,
        "reports": {},
    }


def _load_store(version: str) -> dict[str, Any]:
    """Load the store, or a fresh one when its app/schema version is stale."""
    fresh = _fresh_store(version)
    try:
        data = json.loads(_REPORTED_LOGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return fresh
    if not isinstance(data, dict):
        return fresh
    if (
        str(data.get("version") or "") != fresh["version"]
        or data.get("fingerprint_version") != _FINGERPRINT_VERSION
        or not isinstance(data.get("reports"), dict)
    ):
        # The app (or the fingerprint format) changed: old reports no longer
        # describe the current build, so wipe the store immediately.
        try:
            _save_store(fresh)
        except Exception:
            pass
        return fresh
    fresh["reports"] = {
        key: records
        for key, records in data["reports"].items()
        if isinstance(key, str) and isinstance(records, list)
    }
    return fresh


def _save_store(store: dict[str, Any]) -> None:
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _CACHE_DIR.chmod(0o700)
    atomic_write_json(_REPORTED_LOGS_FILE, store, mode=0o600)


def _feature_key(feature: str | None) -> str:
    text = unicodedata.normalize("NFKC", str(feature or "")).strip().casefold()
    if text.endswith(".sh"):
        text = text[:-3].rstrip()
    if text in _UNIDENTIFIED_FEATURES:
        return ""
    return text


def _current_log_text(logs: str) -> str:
    """Return only the current run's output, without appended history."""
    text = str(logs or "").replace("\r\n", "\n").replace("\r", "\n")
    kept: list[str] = []
    for line in text.split("\n"):
        if line.strip().startswith(_HISTORY_MARKERS):
            break
        kept.append(line.rstrip())
    current = "\n".join(kept).strip()
    return _BLANK_RUNS.sub("\n\n", current)


def _current_and_fingerprint(logs: str) -> tuple[str, str]:
    current = _current_log_text(logs)
    if not current:
        return "", ""
    fingerprint = hashlib.sha256(current.encode("utf-8")).hexdigest()
    return current, fingerprint


def current_log_fingerprint(logs: str) -> str:
    """Fingerprint the reportable part of *logs*, ignoring history sections."""
    return _current_and_fingerprint(logs)[1]


def find_duplicate(
    version: str,
    feature: str | None,
    logs: str,
) -> dict[str, Any] | None:
    """Return the record for an identical log already filed for *feature*."""
    key = _feature_key(feature)
    current, fingerprint = _current_and_fingerprint(logs)
    if not key or not fingerprint:
        return None

    store = _load_store(version)
    for record in store["reports"].get(key, []):
        if not isinstance(record, dict):
            continue
        if record.get("fingerprint") == fingerprint or record.get("log") == current:
            return record
    return None


def remember_report(
    version: str,
    feature: str | None,
    logs: str,
    issue: dict[str, Any] | None = None,
) -> None:
    """Persist a successfully filed report for future duplicate checks."""
    key = _feature_key(feature)
    current, fingerprint = _current_and_fingerprint(logs)
    if not key or not fingerprint:
        return

    store = _load_store(version)
    records = [
        record
        for record in store["reports"].get(key, [])
        if isinstance(record, dict)
        and record.get("fingerprint") != fingerprint
        and record.get("log") != current
    ]
    record: dict[str, Any] = {
        "log": current,
        "fingerprint": fingerprint,
        "timestamp": int(time.time()),
    }
    issue = issue or {}
    for field in ("issue_number", "issue_url"):
        value = issue.get(field)
        if value not in (None, ""):
            record[field] = value
    records.append(record)
    store["reports"][key] = records
    _save_store(store)

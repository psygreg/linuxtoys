"""Cached FlatPark developer-approved app IDs.

FlatPark publishes its app index as JSON at ``SEARCH_INDEX_URL``. Refreshing it
on every catalog build would make rebuild timing depend on a third party, so a
small validated snapshot lives in the caller's cache directory and is reused
for ``TTL_SECONDS``. Failed fetches never publish partial data: the last valid
snapshot is kept until an upstream response parses successfully.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

from .atomic_io import atomic_write_json


SEARCH_INDEX_URL = "https://flatpark.org/search-index.json"
TTL_SECONDS = 24 * 60 * 60

_REQUEST_TIMEOUT_SECONDS = 10
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def _normalize_ids(values) -> list[str] | None:
    """Sorted, deduplicated app IDs, or None if any entry is unusable."""
    normalized = set()
    for value in values:
        if not isinstance(value, str):
            return None
        identifier = value.strip().casefold()
        if not identifier:
            return None
        normalized.add(identifier)
    return sorted(normalized)


def _fingerprint_ids(ids: list[str]) -> str:
    """Hash only the approved-ID set, never the refresh timestamp."""
    canonical = json.dumps(ids, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_EMPTY_FINGERPRINT = _fingerprint_ids([])


def _read_snapshot(path: Path) -> tuple[list[str], float] | None:
    """Return ``(ids, timestamp)`` for a structurally valid local snapshot."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    if not isinstance(document, dict):
        return None

    stored_ids = document.get("ids")
    if not isinstance(stored_ids, list):
        return None
    ids = _normalize_ids(stored_ids)
    if ids is None:
        return None

    stored_time = document.get("timestamp", document.get("updated"))
    if isinstance(stored_time, bool) or not isinstance(stored_time, (int, float)):
        return None
    stored_time = float(stored_time)
    if not math.isfinite(stored_time) or stored_time < 0:
        return None
    return ids, stored_time


def _write_snapshot(path: Path, ids: list[str], timestamp: int) -> None:
    atomic_write_json(
        path,
        {
            "timestamp": timestamp,
            "fingerprint": _fingerprint_ids(ids),
            "ids": ids,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        fsync=True,
    )


def _fetch_index() -> list[str]:
    """Download and validate the search index; raise on any bad response."""
    request = Request(
        SEARCH_INDEX_URL,
        headers={
            "User-Agent": "LinuxToys FlatPark Verified/1",
            "Accept": "application/json",
        },
    )
    with urlopen(request, timeout=_REQUEST_TIMEOUT_SECONDS) as response:
        payload = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(payload) > _MAX_RESPONSE_BYTES:
        raise ValueError("FlatPark search index exceeds size limit")
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("FlatPark search index is not valid JSON") from exc
    if not isinstance(document, list):
        raise ValueError("FlatPark search index is not a JSON array")

    approved = []
    for entry in document:
        if not isinstance(entry, dict):
            raise ValueError("FlatPark search index contains a non-object entry")
        # bool is an int subclass, but a boolean approval flag is not integer 1.
        if type(entry.get("approved")) is not int or entry["approved"] != 1:
            continue
        identifier = entry.get("id")
        if not isinstance(identifier, str):
            continue
        identifier = identifier.strip().casefold()
        if identifier:
            approved.append(identifier)
    return sorted(set(approved))


def load_or_refresh(path: Path, *, force: bool = False) -> list[str]:
    """Return developer-approved FlatPark app IDs, refreshing when needed.

    A valid snapshot younger than ``TTL_SECONDS`` is reused unless *force* is
    set. Network or parsing errors yield the last valid snapshot's IDs (or an
    empty list), whereas a successful fetch with zero approved IDs is persisted
    as a valid empty set.
    """
    path = Path(path)
    cached = _read_snapshot(path)
    if cached is not None and not force:
        ids, timestamp = cached
        if time.time() - timestamp < TTL_SECONDS:
            return ids

    try:
        ids = _fetch_index()
    except (OSError, HTTPException, ValueError, TypeError) as exc:
        logging.warning("FlatPark verified-app snapshot unavailable: %s", exc)
        return cached[0] if cached is not None else []

    try:
        _write_snapshot(path, ids, int(time.time()))
    except OSError as exc:
        logging.warning("Cannot write FlatPark verified-app snapshot %s: %s", path, exc)
        if cached is not None:
            return cached[0]
    return ids


def snapshot_fingerprint(path: Path) -> str:
    """Return a stable SHA-256 fingerprint of the snapshot's approved-ID set."""
    cached = _read_snapshot(Path(path))
    return _EMPTY_FINGERPRINT if cached is None else _fingerprint_ids(cached[0])

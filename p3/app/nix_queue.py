"""Persistent queue for Nix package, service, hardware, extension and flake operations.

Nix operations are declarative: selecting a package for installation or removal
records an operation here and nothing is built until the user presses "Apply Nix
package operations" on the queue view. Service and hardware operations
(configuration modules with editable options), extension operations (plugins of
a host package) and imported-flake removals use the same queue. The queue
survives restarts so a pending rebuild is never lost.

Pending operations are durable user data: the queue lives under the state
directory, not the disposable cache directory. A queue left at the historical
cache location is migrated on first read, a damaged queue is salvaged rather
than silently treated as empty, and the unreadable original is kept beside it.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from .atomic_io import atomic_write_bytes, atomic_write_json

SCHEMA = 2
_VALID_SCOPES = ("home-manager", "system")
_ATTR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_'-]*$")
_LOCK = threading.RLock()
_CHANGE_CALLBACK = None
_LEGACY_MIGRATED = False


def _override_path() -> Path | None:
    value = os.environ.get("LINUXTOYS_NIX_QUEUE")
    return Path(value) if value else None


def _state_home() -> Path:
    return Path(
        os.environ.get("XDG_STATE_HOME")
        or os.path.expanduser("~/.local/state")
    )


def _cache_home() -> Path:
    return Path(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    )


def queue_paths() -> tuple[Path, Path | None]:
    """Return ``(primary, legacy)`` queue paths.

    Pending installs are durable user data, not a rebuildable cache: a cache
    cleaner must never make the queue view believe there is nothing to apply.
    The historical cache path is still read and migrated once.
    """
    override = _override_path()
    if override is not None:
        return override, None
    return (
        _state_home() / "linuxtoys" / "nix" / "queue.json",
        _cache_home() / "linuxtoys" / "nix" / "queue.json",
    )


QUEUE_PATH = queue_paths()[0]


def _migrate_legacy(primary, legacy):
    global _LEGACY_MIGRATED
    if _LEGACY_MIGRATED or legacy is None or legacy == primary:
        return
    if primary.exists():
        _LEGACY_MIGRATED = True
        return
    try:
        data = legacy.read_bytes()
    except OSError:
        _LEGACY_MIGRATED = True
        return
    try:
        atomic_write_bytes(primary, data, mode=0o600, fsync=True)
    except OSError:
        return
    _LEGACY_MIGRATED = True


def effective_queue_path():
    """Path the shell and the app must agree on.

    Prefers the durable state directory; falls back to the historical cache
    location when the state directory is not writable. The legacy queue is
    copied to the chosen path before it is returned.
    """
    primary, legacy = queue_paths()
    _migrate_legacy(primary, legacy)
    if primary.exists():
        return primary
    try:
        primary.parent.mkdir(parents=True, exist_ok=True)
        if os.access(primary.parent, os.W_OK):
            return primary
    except OSError:
        pass
    return legacy or primary


def set_change_callback(callback):
    """Register a GTK-side refresh callback (invoked from any worker thread)."""
    global _CHANGE_CALLBACK
    _CHANGE_CALLBACK = callback


def _notify():
    callback = _CHANGE_CALLBACK
    if callback is None:
        return
    try:
        callback()
    except Exception:
        pass


def _created(record):
    try:
        return int(record.get("created") or 0)
    except (TypeError, ValueError):
        return 0


def _read_text(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _decode_payload(text):
    try:
        payload = json.loads(text)
    except (ValueError, TypeError, UnicodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _salvage_operations(text):
    """Recover operation objects from a damaged/truncated queue file."""
    decoder = json.JSONDecoder()
    recovered = []
    for match in re.finditer(r"\{", text):
        try:
            payload, _end = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        operations = payload.get("operations")
        if isinstance(operations, list):
            recovered.extend(
                record for record in operations if isinstance(record, dict)
            )
            continue
        if any(
            key in payload
            for key in ("attr", "service", "host", "id")
        ) and "scope" in payload:
            recovered.append(payload)
    return recovered


def _clean_operations(operations):
    clean = []
    seen = set()
    for record in operations:
        if not isinstance(record, dict):
            continue
        kind = str(record.get("kind") or "package").strip() or "package"
        if kind not in ("package", "extension", "service", "hardware", "flake"):
            continue
        scope = str(record.get("scope") or "").strip()
        action = str(record.get("action") or "").strip()
        if scope not in _VALID_SCOPES:
            continue
        if action not in ("install", "remove"):
            continue
        if kind == "extension":
            host = str(record.get("host") or "").strip()
            extension = str(record.get("extension") or "").strip()
            if not _ATTR_RE.fullmatch(host) or not _ATTR_RE.fullmatch(extension):
                continue
            entry = {
                "id": str(
                    record.get("id")
                    or f"nix-ext:{host}:{extension}:{scope}"
                ),
                "kind": "extension",
                "host": host,
                "extension": extension,
                "name": str(record.get("name") or extension),
                "scope": scope,
                "action": action,
                "version": str(record.get("version") or ""),
                "icon": str(record.get("icon") or "nix.svg"),
                "created": _created(record),
            }
        elif kind == "service":
            service = str(
                record.get("service") or record.get("attr") or ""
            ).strip()
            if not _ATTR_RE.fullmatch(service):
                continue
            raw_options = record.get("options")
            options = {}
            if isinstance(raw_options, dict):
                for path, value in raw_options.items():
                    path = str(path or "").strip()
                    if not path or len(path) > 256:
                        continue
                    if not all(part for part in path.split(".")):
                        continue
                    if isinstance(value, (bool, int, float, str)):
                        options[path] = value
                    elif isinstance(value, list) and all(
                        isinstance(item, str) for item in value
                    ):
                        options[path] = value
            entry = {
                "id": str(
                    record.get("id")
                    or f"nix-service:{service}:{scope}"
                ),
                "kind": "service",
                "service": service,
                "attr": service,
                "name": str(record.get("name") or service),
                "scope": scope,
                "action": action,
                "options": options,
                "version": str(record.get("version") or ""),
                "icon": str(record.get("icon") or "nix.svg"),
                "created": _created(record),
            }
        elif kind == "hardware":
            hardware = str(
                record.get("hardware") or record.get("attr") or ""
            ).strip()
            if not _ATTR_RE.fullmatch(hardware):
                continue
            if scope != "system":
                continue
            raw_options = record.get("options")
            options = {}
            if isinstance(raw_options, dict):
                for path, value in raw_options.items():
                    path = str(path or "").strip()
                    if not path or len(path) > 256:
                        continue
                    if not all(part for part in path.split(".")):
                        continue
                    if isinstance(value, (bool, int, float, str)):
                        options[path] = value
                    elif isinstance(value, list) and all(
                        isinstance(item, str) for item in value
                    ):
                        options[path] = value
            entry = {
                "id": str(
                    record.get("id")
                    or f"nix-hardware:{hardware}:system"
                ),
                "kind": "hardware",
                "hardware": hardware,
                "attr": hardware,
                "name": str(record.get("name") or hardware),
                "scope": "system",
                "action": action,
                "options": options,
                "version": str(record.get("version") or ""),
                "icon": str(record.get("icon") or "nix.svg"),
                "created": _created(record),
            }
        elif kind == "flake":
            # Imported flakes are removed as a group of state-record ids; the
            # same reference can be imported at both configuration levels.
            if action != "remove":
                continue
            raw_ids = record.get("ids")
            ids = []
            if isinstance(raw_ids, list):
                for value in raw_ids:
                    value = str(value or "").strip()
                    if (
                        not value
                        or len(value) > 4096
                        or any(ord(character) < 32 for character in value)
                        or value in ids
                    ):
                        continue
                    ids.append(value)
            if not ids:
                continue
            raw_scopes = record.get("scopes")
            if isinstance(raw_scopes, str):
                raw_scopes = [raw_scopes]
            scopes = []
            for value in list(raw_scopes or ()) + [scope]:
                value = str(value or "").strip()
                if value in _VALID_SCOPES and value not in scopes:
                    scopes.append(value)
            if not scopes:
                continue
            reference = str(
                record.get("reference") or record.get("name") or ""
            ).strip()
            entry = {
                "id": str(
                    record.get("id") or f"nix-flake:{reference or ids[0]}"
                ),
                "kind": "flake",
                "reference": reference,
                "name": str(record.get("name") or reference or ids[0]),
                "ids": ids,
                "scope": scopes[0],
                "scopes": scopes,
                "action": "remove",
                "version": str(record.get("version") or ""),
                "icon": str(record.get("icon") or "nix.svg"),
                "created": _created(record),
            }
        else:
            attr = str(record.get("attr") or "").strip()
            if not _ATTR_RE.fullmatch(attr):
                continue
            entry = {
                "id": str(record.get("id") or f"nix:{attr}:{scope}"),
                "kind": "package",
                "attr": attr,
                "name": str(record.get("name") or attr),
                "scope": scope,
                "action": action,
                "version": str(record.get("version") or ""),
                "icon": str(record.get("icon") or "nix.svg"),
                "created": _created(record),
            }
        if entry["id"] in seen:
            continue
        seen.add(entry["id"])
        clean.append(entry)
    return clean


def _payload(operations):
    return {"schema": SCHEMA, "operations": _clean_operations(operations)}


def _backup_text(path, text, suffix=".corrupt"):
    try:
        atomic_write_bytes(
            path.with_name(path.name + suffix),
            text.encode("utf-8", errors="replace"),
            mode=0o600,
            fsync=True,
        )
    except OSError:
        pass


def _read():
    primary, legacy = queue_paths()
    _migrate_legacy(primary, legacy)
    text = _read_text(primary)
    if text is None and not primary.exists() and legacy is not None:
        text = _read_text(legacy)
    if text is None or not text.strip():
        return {"schema": SCHEMA, "operations": []}
    payload = _decode_payload(text)
    if payload is None:
        operations = _clean_operations(_salvage_operations(text))
        # Persist recovered operations so the queue view and the shell apply
        # pass see the same state instead of one silently ignoring the file.
        _backup_text(effective_queue_path(), text)
        if operations:
            try:
                _write(_payload(operations))
            except OSError:
                pass
        return _payload(operations)
    raw_operations = payload.get("operations")
    raw_operations = raw_operations if isinstance(raw_operations, list) else []
    operations = _clean_operations(raw_operations)
    if len(operations) != len(raw_operations):
        # Malformed records are dropped from the actionable view, but the
        # original file is kept for inspection/recovery.
        _backup_text(effective_queue_path(), text)
    return _payload(operations)


def _backup_unreadable(path):
    text = _read_text(path)
    if not text or not text.strip():
        return
    if _decode_payload(text) is not None:
        return
    _backup_text(path, text)


def _write(payload):
    path = effective_queue_path()
    _backup_unreadable(path)
    atomic_write_json(path, payload, separators=(",", ":"), fsync=True)


def repair_needed():
    """Whether the raw queue contains records the app would drop or dedupe."""
    primary, legacy = queue_paths()
    _migrate_legacy(primary, legacy)
    path = primary if primary.exists() else (legacy or primary)
    text = _read_text(path)
    if text is None or not text.strip():
        return False
    payload = _decode_payload(text)
    if payload is None:
        raw_operations = _salvage_operations(text)
    else:
        value = payload.get("operations")
        raw_operations = value if isinstance(value, list) else []
    return len(_clean_operations(raw_operations)) != len(raw_operations)


def repair():
    """Salvage whatever a damaged queue still contains and rewrite it.

    Returns the number of operations recovered. The unreadable original is
    kept next to the repaired queue as ``queue.json.corrupt``.
    """
    primary, legacy = queue_paths()
    _migrate_legacy(primary, legacy)
    path = primary if primary.exists() else (legacy or primary)
    text = _read_text(path)
    if text is None:
        return 0
    payload = _decode_payload(text)
    if payload is None:
        raw_operations = _salvage_operations(text)
    else:
        value = payload.get("operations")
        raw_operations = value if isinstance(value, list) else []
    operations = _clean_operations(raw_operations)
    if len(operations) != len(raw_operations):
        _backup_text(effective_queue_path(), text)
    _write(_payload(operations))
    return len(operations)


def snapshot():
    """Return the current operations, reloading shell-side queue changes."""
    with _LOCK:
        return list(_read()["operations"])


def pending():
    return bool(snapshot())


def pending_for(attr, scope=None):
    attr = str(attr or "").strip()
    scope = str(scope or "").strip()
    return [
        record
        for record in snapshot()
        if record.get("kind") == "package"
        and record.get("attr") == attr
        and (not scope or record.get("scope") == scope)
    ]


def pending_service_for(service, scope=None, action=None):
    """Pending service operations for one service attribute."""
    service = str(service or "").strip()
    scope = str(scope or "").strip()
    action = str(action or "").strip()
    return [
        record
        for record in snapshot()
        if record.get("kind") == "service"
        and str(record.get("service") or record.get("attr") or "") == service
        and (not scope or record.get("scope") == scope)
        and (not action or record.get("action") == action)
    ]


def pending_hardware_for(hardware, action=None):
    """Pending hardware operations for one NixOS hardware attribute."""
    hardware = str(hardware or "").strip()
    action = str(action or "").strip()
    return [
        record
        for record in snapshot()
        if record.get("kind") == "hardware"
        and str(record.get("hardware") or record.get("attr") or "") == hardware
        and (not action or record.get("action") == action)
    ]


def pending_extension_for(host, scope=None, action=None):
    """Pending extension operations for one host."""
    host = str(host or "").strip()
    scope = str(scope or "").strip()
    action = str(action or "").strip()
    return [
        record
        for record in snapshot()
        if record.get("kind") == "extension"
        and record.get("host") == host
        and (not scope or record.get("scope") == scope)
        and (not action or record.get("action") == action)
    ]


def pending_flake_for(info=None):
    """Return the pending flake-removal record matching one installed flake."""
    info = info if isinstance(info, dict) else {}
    ids = {
        str(value or "").strip()
        for value in (info.get("nix_flake_ids") or ())
        if str(value or "").strip()
    }
    direct_id = str(info.get("id") or "").strip()
    if direct_id:
        ids.add(direct_id)
    reference = str(
        info.get("nix_flake_reference")
        or info.get("reference")
        or ""
    ).strip()
    for record in snapshot():
        if record.get("kind") != "flake" or record.get("action") != "remove":
            continue
        if ids & set(record.get("ids") or ()):
            return record
        if reference and str(record.get("reference") or "").strip() == reference:
            return record
    return None


def removal_pending(info):
    """Whether this installed Nix item already has a queued removal."""
    if not isinstance(info, dict):
        return False
    source = str(info.get("appstream_source") or "").strip()
    if source == "nix-flake" or info.get("is_nix_flake"):
        return pending_flake_for(info) is not None
    if (
        source != "nix"
        and not info.get("is_nix_package")
        and not str(info.get("nix_name") or "").strip()
    ):
        return False
    attr = str(info.get("nix_name") or info.get("package-name") or "").strip()
    if not attr:
        return False
    return any(
        record.get("action") == "remove"
        and (
            (record.get("kind") == "package" and record.get("attr") == attr)
            or (
                record.get("kind") == "service"
                and str(record.get("service") or record.get("attr") or "")
                == attr
            )
            or (
                record.get("kind") == "hardware"
                and str(record.get("hardware") or record.get("attr") or "")
                == attr
            )
        )
        for record in snapshot()
    )


def install_queued(info):
    """Whether a Nix package/service/extension install for this item is pending."""
    if not isinstance(info, dict):
        return False
    attr = str(info.get("nix_name") or info.get("package-name") or "").strip()
    if not attr:
        return False
    scope = str(info.get("nix_scope") or "").strip()
    for record in snapshot():
        kind = record.get("kind")
        if kind == "package":
            if record.get("attr") == attr:
                return True
        elif kind == "service":
            if str(record.get("service") or record.get("attr") or "") == attr:
                return True
        elif kind == "extension":
            if (
                record.get("action") == "install"
                and str(record.get("host") or "") == attr
                and (not scope or str(record.get("scope") or "").strip() == scope)
            ):
                return True
    return False


def removal_scopes(info):
    """Return every scope where a package/service/hardware is installed or pending.

    Nix has no single canonical level: the same attribute can be selected in
    both the Home Manager and NixOS system modules. Removal actions use this so
    queueing one removal covers every applied/pending level, matching the old
    ``nix_remove_packages`` transaction that dropped the attribute everywhere.
    """
    attr = str(info.get("nix_name") or info.get("package-name") or "").strip()
    if not _ATTR_RE.fullmatch(attr):
        return []
    scopes = []

    def remember(scope):
        scope = str(scope or "").strip()
        if scope in _VALID_SCOPES and scope not in scopes:
            scopes.append(scope)

    configured = info.get("nix_scopes") or ()
    # Service catalog entries publish every level the host can manage in
    # ``nix_scopes``; that is availability, not installation. Only an
    # installed row's declared scopes describe applied state. App-page/catalog
    # entries are resolved from the modules below instead, so a removal does
    # not schedule an unnecessary rebuild of an untouched level.
    if info.get("installed_nix_entry"):
        if isinstance(configured, str):
            configured = [configured]
        for scope in configured:
            remember(scope)
    try:
        from . import nix_catalog

        for scope, attrs in (nix_catalog.installed_packages() or {}).items():
            if attr in (attrs or ()):
                remember(scope)
    except Exception:
        pass
    try:
        from . import nix_services

        for scope in nix_services.installed_service_scopes(attr):
            remember(scope)
    except Exception:
        pass
    try:
        from . import nix_hardware

        if (
            info.get("nix_hardware") or info.get("is_nix_hardware")
        ) and attr in nix_hardware.installed_hardware():
            remember("system")
    except Exception:
        pass
    for record in snapshot():
        if (
            str(record.get("attr") or record.get("service") or record.get("hardware") or "")
            == attr
        ):
            remember(record.get("scope"))
    if not scopes:
        remember(info.get("nix_scope"))
    return scopes


def add_removal(info, scope=None):
    """Queue removal of one package, service or hardware selection at every affected scope."""
    attr = str(info.get("nix_name") or info.get("package-name") or "").strip()
    if not _ATTR_RE.fullmatch(attr):
        raise ValueError("Invalid Nix package name")
    requested = str(scope or "").strip()
    scopes = [requested] if requested else removal_scopes(info)
    if not scopes:
        scopes = [str(info.get("nix_scope") or "home-manager").strip()]
    record_id = None
    for item in scopes:
        record_id = add(info, action="remove", scope=item)
    return record_id


def add_flake_removal(info):
    """Queue removal of one imported flake in every imported scope."""
    if not isinstance(info, dict):
        raise ValueError("Invalid Nix flake record")
    try:
        from . import nix_flakes
    except Exception as error:
        raise ValueError(f"Nix flake state is unavailable: {error}") from error

    raw_ids = info.get("nix_flake_ids") or info.get("ids") or ()
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    ids = []
    for value in raw_ids:
        value = str(value or "").strip()
        if value and value not in ids and not any(
            ord(character) < 32 for character in value
        ):
            ids.append(value)
    reference = str(
        info.get("nix_flake_reference")
        or info.get("reference")
        or info.get("name")
        or ""
    ).strip()
    direct_id = str(info.get("id") or "").strip()
    if direct_id and direct_id not in ids:
        try:
            known_ids = {
                str(record.get("id") or "")
                for record in nix_flakes.imports()
            }
        except Exception:
            known_ids = set()
        if direct_id in known_ids:
            ids.append(direct_id)
    if not ids and reference:
        try:
            ids = list(nix_flakes.record_ids_for_reference(reference))
        except Exception:
            ids = []
    if not ids:
        raise ValueError("No imported Nix flake was selected")

    raw_scopes = info.get("nix_flake_scopes") or info.get("scopes") or ()
    if isinstance(raw_scopes, str):
        raw_scopes = [raw_scopes]
    scopes = []
    for value in list(raw_scopes) + [info.get("scope")]:
        value = str(value or "").strip()
        if value in _VALID_SCOPES and value not in scopes:
            scopes.append(value)
    if not scopes:
        wanted = set(ids)
        try:
            known_records = nix_flakes.imports()
        except Exception:
            known_records = []
        for record in known_records:
            if str(record.get("id") or "") in wanted:
                scope = str(record.get("scope") or "").strip()
                if scope in _VALID_SCOPES and scope not in scopes:
                    scopes.append(scope)
    if not scopes:
        for value in ids:
            scope = value.split(":", 1)[0]
            if scope in _VALID_SCOPES and scope not in scopes:
                scopes.append(scope)
    if not scopes:
        raise ValueError("No imported Nix flake scope was found")

    display = str(
        info.get("name")
        or info.get("description")
        or reference
        or ids[0]
    ).strip() or ids[0]
    record_id = (
        f"nix-flake:{reference or ids[0]}:{','.join(sorted(scopes))}"
    )
    with _LOCK:
        payload = _read()
        operations = [
            record
            for record in payload["operations"]
            if not (
                record.get("kind") == "flake"
                and (
                    str(record.get("id") or "") == record_id
                    or set(record.get("ids") or ()) & set(ids)
                )
            )
        ]
        operations.append(
            {
                "id": record_id,
                "kind": "flake",
                "reference": reference,
                "name": display,
                "ids": ids,
                "scope": scopes[0],
                "scopes": scopes,
                "action": "remove",
                "version": str(
                    info.get("nix_version") or info.get("appstream_version") or ""
                ),
                "icon": str(info.get("icon") or "nix.svg"),
                "created": int(time.time()),
            }
        )
        _write({"schema": SCHEMA, "operations": operations})
    _notify()
    return record_id


def _service_capability(info, scope=None):
    """Resolve a service capability, refreshing discovery once if needed."""
    try:
        from . import nix_services
    except Exception:
        return None
    if not nix_services.enabled():
        return None
    requested = str(scope or "").strip()
    name = str(
        (info or {}).get("nix_name")
        or (info or {}).get("package-name")
        or ""
    ).strip()
    service = (
        nix_services.service_for_name(name, requested)
        if requested
        else nix_services.service_for(info)
    )
    if service is not None:
        return service
    if not nix_services.cache_valid():
        try:
            nix_services.load_or_refresh()
        except Exception:
            return None
        service = (
            nix_services.service_for_name(name, requested)
            if requested
            else nix_services.service_for(info)
        )
    return service


def _service_scopes(info):
    """Levels where this attribute is installed, queued or (as a fallback) available."""
    try:
        from . import nix_services
    except Exception:
        return []
    name = str(
        (info or {}).get("nix_name")
        or (info or {}).get("package-name")
        or ""
    ).strip()
    if not name:
        return []
    scopes = []
    for scope in nix_services.installed_service_scopes(name):
        if scope not in scopes:
            scopes.append(scope)
    for record in snapshot():
        if record.get("kind") != "service":
            continue
        if str(record.get("service") or record.get("attr") or "") != name:
            continue
        scope = str(record.get("scope") or "").strip()
        if scope and scope not in scopes:
            scopes.append(scope)
    if scopes:
        return scopes
    for capability in nix_services.service_capabilities(name).values():
        scope = str(capability.get("scope") or "").strip()
        if scope and scope not in scopes:
            scopes.append(scope)
    return scopes


def _hardware_capability(info, scope=None):
    """Resolve a hardware capability, refreshing discovery once if needed."""
    try:
        from . import nix_hardware
    except Exception:
        return None
    if not nix_hardware.enabled():
        return None
    requested = str(scope or "").strip()
    if requested and requested != "system":
        return None
    name = str(
        (info or {}).get("nix_name")
        or (info or {}).get("hardware")
        or (info or {}).get("package-name")
        or ""
    ).strip()
    hardware = nix_hardware.hardware_for_name(name)
    if hardware is not None:
        return hardware
    if not nix_hardware.cache_valid():
        try:
            nix_hardware.load_or_refresh()
        except Exception:
            return None
        hardware = nix_hardware.hardware_for_name(name)
    return hardware


def _hardware_active(info):
    """Whether this entry is explicitly hardware-backed."""
    if not isinstance(info, dict):
        return False
    return bool(info.get("nix_hardware") or info.get("is_nix_hardware"))


def add(info, action="install", scope=None, allow_uncatalogued=False):
    """Queue one package, service or hardware operation, replacing opposites.

    ``allow_uncatalogued`` skips the snapshot membership refusal for explicit
    script targets (``nix:<attr>``) whose package may be newer than the cached
    nixpkgs snapshot. Platform metadata checks still apply.
    """
    attr = str(info.get("nix_name") or info.get("package-name") or "").strip()
    if not _ATTR_RE.fullmatch(attr):
        raise ValueError("Invalid Nix package name")
    action = str(action or "install").strip()
    if action not in ("install", "remove"):
        raise ValueError("Invalid Nix operation")
    requested = str(scope or info.get("nix_scope") or "").strip()
    if action == "remove" and _hardware_active(info):
        return add_hardware(info, action="remove")
    if action == "install" and info.get("nix_hardware"):
        return add_hardware(info, action="install")
    if action == "remove":
        service_scopes = _service_scopes(info)
        if requested:
            service_scopes = (
                [requested] if requested in service_scopes else []
            )
        if service_scopes:
            record_id = None
            for service_scope in service_scopes:
                record_id = add_service(
                    info, action="remove", scope=service_scope
                )
            return record_id
    service = _service_capability(info, requested or None)
    if service is not None:
        return add_service(
            info, action=action, scope=service.get("scope") or requested
        )
    try:
        from . import nix_services

        if nix_services.service_unavailable_on_host(attr):
            raise ValueError(
                "This package is only available as a Nix service whose level "
                "is not available on this host"
            )
    except ValueError:
        raise
    except Exception:
        pass
    # A catalog attribute backed by a service module must never be installed
    # as a bare package: the package alone has no daemon/udev units.
    return _add_package(
        info,
        action=action,
        scope=scope,
        allow_uncatalogued=allow_uncatalogued,
    )


def _add_package(info, action="install", scope=None, allow_uncatalogued=False):
    attr = str(info.get("nix_name") or info.get("package-name") or "").strip()
    if not _ATTR_RE.fullmatch(attr):
        raise ValueError("Invalid Nix package name")
    scope = str(scope or info.get("nix_scope") or "home-manager").strip()
    if scope not in _VALID_SCOPES:
        raise ValueError("Invalid Nix install scope")
    action = str(action or "install").strip()
    if action not in ("install", "remove"):
        raise ValueError("Invalid Nix operation")
    if action == "install":
        try:
            from . import nix_metadata

            if not nix_metadata.package_supported_on_host(info):
                raise ValueError(
                    "This Nix package is not available for this architecture"
                )
        except ImportError:
            pass
        if not allow_uncatalogued:
            try:
                from . import nix_catalog

                if (
                    nix_catalog.cached_path() is not None
                    and not nix_catalog.attr_available(attr)
                ):
                    raise ValueError(
                        "This Nix package is not available on this architecture"
                    )
            except ImportError:
                pass
    name = str(info.get("name") or attr).strip() or attr
    record_id = f"nix:{attr}:{scope}"
    with _LOCK:
        payload = _read()
        operations = [
            record
            for record in payload["operations"]
            if not (
                record.get("kind") == "package"
                and record.get("attr") == attr
                and record.get("scope") == scope
            )
        ]
        if action == "remove":
            # Removing a host also retires its pending extension operations;
            # the apply pass drops any installed selection as well.
            operations = [
                record
                for record in operations
                if not (
                    record.get("kind") == "extension"
                    and record.get("host") == attr
                    and record.get("scope") == scope
                )
            ]
        operations.append(
            {
                "id": record_id,
                "kind": "package",
                "attr": attr,
                "name": name,
                "scope": scope,
                "action": action,
                "version": str(info.get("nix_version") or info.get("appstream_version") or ""),
                "icon": str(info.get("icon") or "nix.svg"),
                "created": int(time.time()),
            }
        )
        _write({"schema": SCHEMA, "operations": operations})
    _notify()
    return record_id


def add_service(info, action="install", scope=None, options=None):
    """Queue one Nix service install/removal with its option overrides.

    The level comes from the resolved capability: Home Manager services are
    user-level and work anywhere Home Manager is available; NixOS services are
    system-level. ``options`` maps option paths to values; values equal to the
    current defaults are not stored, so modules keep tracking upstream defaults
    for untouched options.
    """
    name = str(
        info.get("nix_name")
        or info.get("service")
        or info.get("package-name")
        or ""
    ).strip()
    if not _ATTR_RE.fullmatch(name):
        raise ValueError("Invalid Nix service name")
    action = str(action or "install").strip()
    if action not in ("install", "remove"):
        raise ValueError("Invalid Nix service operation")

    try:
        from . import nix_services

        if not nix_services.enabled():
            raise ValueError(
                "Nix services require Home Manager or a NixOS system configuration"
            )
        requested = str(scope or info.get("nix_scope") or "").strip()
        service = nix_services.service_for_name(name, requested)
        if service is None and action == "install":
            service = _service_capability(info, requested or None)
        service_scope = str((service or {}).get("scope") or requested).strip()
        if not service_scope:
            installed = nix_services.installed_service_scopes(name)
            service_scope = installed[0] if installed else "home-manager"
        if service_scope not in nix_services.scopes():
            raise ValueError(
                f"The {service_scope} service level is not available on this host"
            )
        if (
            service is None
            and action == "install"
            and not nix_services.is_installed(info)
        ):
            raise ValueError(
                "This service is not available in the current service revision"
            )
        overrides = (
            nix_services.overrides_from_values(service or {}, options or {})
            if service is not None
            else {}
        )
    except ValueError:
        raise
    except Exception:
        service = None
        service_scope = str(scope or "home-manager").strip()
        overrides = {}

    display = str(info.get("name") or name).strip() or name
    record_id = f"nix-service:{name}:{service_scope}"
    with _LOCK:
        payload = _read()
        operations = [
            record
            for record in payload["operations"]
            if not (
                record.get("kind") == "service"
                and str(record.get("service") or record.get("attr") or "") == name
                and record.get("scope") == service_scope
            )
            and not (
                record.get("kind") == "package"
                and record.get("attr") == name
                and record.get("scope") == service_scope
            )
        ]
        if action == "install" and options is None:
            # A plain Install action must not clear options the user already
            # saved on a pending service record or on an installed service.
            previous = [
                record
                for record in payload["operations"]
                if record.get("kind") == "service"
                and str(record.get("service") or record.get("attr") or "") == name
                and record.get("scope") == service_scope
                and record.get("action") == "install"
            ]
            if previous:
                overrides = dict(previous[-1].get("options") or {})
            else:
                try:
                    installed_state = nix_services.read_state(
                        nix_services.module_path(service_scope)
                    )
                    overrides = dict(
                        installed_state.get(name, {}).get("options") or {}
                    )
                except Exception:
                    pass
        operations.append(
            {
                "id": record_id,
                "kind": "service",
                "service": name,
                "attr": name,
                "name": display,
                "scope": service_scope,
                "action": action,
                "options": dict(sorted(overrides.items())) if action == "install" else {},
                "version": str(
                    info.get("nix_version") or info.get("appstream_version") or ""
                ),
                "icon": str(info.get("icon") or "nix.svg"),
                "created": int(time.time()),
            }
        )
        _write({"schema": SCHEMA, "operations": operations})
    _notify()
    return record_id


def set_service_options(info, values, scope=None):
    """Queue a service option update, skipping a no-op when already installed."""
    name = str(
        info.get("nix_name")
        or info.get("service")
        or info.get("package-name")
        or ""
    ).strip()
    if not _ATTR_RE.fullmatch(name):
        raise ValueError("Invalid Nix service name")
    try:
        from . import nix_services
    except Exception as error:
        raise ValueError(f"Nix service metadata is unavailable: {error}") from error
    service = _service_capability(info, scope)
    if service is None:
        raise ValueError(
            "This service is not available in the current service revision"
        )
    service_scope = str(service.get("scope") or scope or "home-manager")
    overrides = nix_services.overrides_from_values(service, values or {})
    if (
        not pending_service_for(name, service_scope)
        and name in nix_services.installed_services(service_scope)
    ):
        installed = nix_services.read_state(
            nix_services.module_path(service_scope)
        )
        current = installed.get(name, {}).get("options", {})
        if dict(sorted(current.items())) == dict(sorted(overrides.items())):
            return None
    return add_service(
        info, action="install", scope=service_scope, options=values
    )


def add_hardware(info, action="install", options=None):
    """Queue one NixOS hardware install/removal with its option overrides.

    Hardware is system-level by construction: it only exists on NixOS and its
    selections render into the generated system hardware module.
    """
    name = str(
        info.get("nix_name")
        or info.get("hardware")
        or info.get("package-name")
        or ""
    ).strip()
    if not _ATTR_RE.fullmatch(name):
        raise ValueError("Invalid Nix hardware name")
    action = str(action or "install").strip()
    if action not in ("install", "remove"):
        raise ValueError("Invalid Nix hardware operation")

    try:
        from . import nix_hardware

        if not nix_hardware.enabled():
            raise ValueError(
                "Nix hardware support requires NixOS with a resolved system "
                "configuration"
            )
        hardware = nix_hardware.hardware_for_name(name)
        if hardware is None and action == "install":
            hardware = _hardware_capability(info)
        if hardware is None and action == "install" and not nix_hardware.is_installed(info):
            raise ValueError(
                "This hardware module is not available in the current NixOS revision"
            )
        overrides = (
            nix_hardware.overrides_from_values(hardware or {}, options or {})
            if hardware is not None
            else {}
        )
    except ValueError:
        raise
    except Exception:
        hardware = None
        overrides = {}

    display = str(info.get("name") or name).strip() or name
    record_id = f"nix-hardware:{name}:system"
    with _LOCK:
        payload = _read()
        operations = [
            record
            for record in payload["operations"]
            if not (
                record.get("kind") == "hardware"
                and str(record.get("hardware") or record.get("attr") or "")
                == name
                and record.get("scope") == "system"
            )
        ]
        if action == "install" and options is None:
            # A plain install action must not clear options the user already
            # saved on a pending hardware record or on an installed selection.
            previous = [
                record
                for record in payload["operations"]
                if record.get("kind") == "hardware"
                and str(record.get("hardware") or record.get("attr") or "")
                == name
                and record.get("scope") == "system"
                and record.get("action") == "install"
            ]
            if previous:
                overrides = dict(previous[-1].get("options") or {})
            else:
                try:
                    from . import nix_hardware

                    installed_state = nix_hardware.read_state(
                        nix_hardware.module_path()
                    )
                    overrides = dict(
                        installed_state.get(name, {}).get("options") or {}
                    )
                except Exception:
                    pass
        operations.append(
            {
                "id": record_id,
                "kind": "hardware",
                "hardware": name,
                "attr": name,
                "name": display,
                "scope": "system",
                "action": action,
                "options": dict(sorted(overrides.items())) if action == "install" else {},
                "version": str(
                    info.get("nix_version") or info.get("appstream_version") or ""
                ),
                "icon": str(info.get("icon") or "nix.svg"),
                "created": int(time.time()),
            }
        )
        _write({"schema": SCHEMA, "operations": operations})
    _notify()
    return record_id


def set_hardware_options(info, values):
    """Queue a hardware option update, skipping a no-op when already installed."""
    name = str(
        info.get("nix_name")
        or info.get("hardware")
        or info.get("package-name")
        or ""
    ).strip()
    if not _ATTR_RE.fullmatch(name):
        raise ValueError("Invalid Nix hardware name")
    try:
        from . import nix_hardware
    except Exception as error:
        raise ValueError(f"Nix hardware metadata is unavailable: {error}") from error
    hardware = _hardware_capability(info)
    if hardware is None:
        raise ValueError(
            "This hardware module is not available in the current NixOS revision"
        )
    overrides = nix_hardware.overrides_from_values(hardware, values or {})
    if (
        not pending_hardware_for(name)
        and name in nix_hardware.installed_hardware()
    ):
        installed = nix_hardware.read_state(nix_hardware.module_path())
        current = installed.get(name, {}).get("options", {})
        if dict(sorted(current.items())) == dict(sorted(overrides.items())):
            return None
    return add_hardware(info, action="install", options=values)


def add_extension(info, action="install", scope=None):
    """Queue one plugin install/removal for a Nix host package.

    ``info`` is the extension payload produced by ``nix_extensions`` (or the
    app-page row carrying the same fields). Installations are validated against
    the current discovery cache; removals remain possible after a nixpkgs
    update so a stale selection is never undeletable.
    """
    host = str(
        info.get("nix_ext_host")
        or info.get("parent_id")
        or info.get("nix_name")
        or ""
    ).strip()
    extension = str(
        info.get("nix_ext_attr")
        or info.get("extension")
        or ""
    ).strip()
    if not _ATTR_RE.fullmatch(host):
        raise ValueError("Invalid Nix extension host package")
    if not _ATTR_RE.fullmatch(extension):
        raise ValueError("Invalid Nix extension name")
    action = str(action or "install").strip()
    if action not in ("install", "remove"):
        raise ValueError("Invalid Nix extension operation")
    scope = str(
        scope or info.get("nix_ext_scope") or info.get("nix_scope") or ""
    ).strip()
    if scope not in _VALID_SCOPES:
        try:
            from . import nix_catalog

            available = nix_catalog.scopes()
        except Exception:
            available = []
        if "home-manager" in available:
            scope = "home-manager"
        elif "system" in available:
            scope = "system"
        else:
            raise ValueError("No Nix install scope is available")
    if action == "install":
        from . import nix_extensions

        cap = nix_extensions.cached_capabilities().get(host)
        if cap is None or extension not in {
            item["attr"] for item in cap.get("plugins") or ()
        }:
            raise ValueError(
                "This Nix extension is not available in the current nixpkgs revision"
            )
    name = str(info.get("name") or extension).strip() or extension
    record_id = f"nix-ext:{host}:{extension}:{scope}"
    with _LOCK:
        payload = _read()
        operations = [
            record
            for record in payload["operations"]
            if not (
                record.get("kind") == "extension"
                and record.get("host") == host
                and record.get("extension") == extension
                and record.get("scope") == scope
            )
        ]
        if action == "install":
            # Installing an extension implies keeping its host installed, so a
            # pending host removal queued earlier is superseded.
            operations = [
                record
                for record in operations
                if not (
                    record.get("kind") != "extension"
                    and record.get("attr") == host
                    and record.get("scope") == scope
                    and record.get("action") == "remove"
                )
            ]
        operations.append(
            {
                "id": record_id,
                "kind": "extension",
                "host": host,
                "extension": extension,
                "name": name,
                "scope": scope,
                "action": action,
                "version": str(info.get("version") or ""),
                "icon": str(info.get("icon") or "nix.svg"),
                "created": int(time.time()),
            }
        )
        _write({"schema": SCHEMA, "operations": operations})
    _notify()
    return record_id


def remove(record_id):
    with _LOCK:
        payload = _read()
        operations = [record for record in payload["operations"] if record["id"] != record_id]
        if len(operations) == len(payload["operations"]):
            return False
        _write({"schema": SCHEMA, "operations": operations})
    _notify()
    return True


def install_state(info):
    """Resolve the app-page state for a Nix source selection."""
    attr = str(info.get("nix_name") or info.get("package-name") or "").strip()
    scope = str(info.get("nix_scope") or "").strip()
    # A service can live in either level, and a removal may be queued for a
    # different/larger scope set than the selected source. Any pending
    # package/service operation for the attribute keeps the page actionable
    # through the queue view, whether it installs or removes.
    if pending_service_for(attr) or pending_for(attr):
        return "nix_queued"
    try:
        from . import nix_services

        if nix_services.is_installed(info):
            return "installed"
    except Exception:
        pass
    # A queued plugin install will wrap (and therefore install) its host on
    # apply, so the app page already counts it as queued.
    if pending_extension_for(attr, scope or None, action="install"):
        return "nix_queued"
    from . import nix_catalog

    if nix_catalog.is_installed(info):
        return "installed"
    return "available"

"""Detect and explain root-filesystem out-of-space failures."""

import re

DEFAULT_DISK_FULL_TITLE = "Not enough space on the root drive"
DEFAULT_DISK_FULL_MESSAGE = (
    "'{name}' failed because the root (/) drive is out of space. "
    "Packages are installed on /, so free up space there and try again — "
    "free disk space on other drives does not help.\n\nDetails:\n{details}"
)

_OUT_OF_SPACE_RE = re.compile(
    r"(?:no\s+space\s+left\s+on\s+device|"
    r"\bENOSPC\b|"
    r"\berrno\s*[:=]?\s*28\b|"
    r"\bnot\s+enough\s+(?:free\s+)?(?:disk\s+)?space\b|"
    r"\binsufficient\s+(?:free\s+)?(?:disk\s+)?space\b|"
    r"\bdisk\s+(?:is\s+)?full\b|"
    r"\bno\s+(?:free\s+)?(?:disk\s+)?space\s+(?:left|available|remaining)\b|"
    r"\bthere\s+is\s+not\s+enough\s+space\s+left\b)",
    re.IGNORECASE,
)


def is_out_of_space_error(text):
    """Return whether terminal/package output reports a full filesystem."""
    return bool(_OUT_OF_SPACE_RE.search(str(text or "")))


def out_of_space_detail(text):
    """Return the last line that reports the full filesystem, else ''."""
    detail = ""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if stripped and is_out_of_space_error(stripped):
            detail = stripped
    return detail


def disk_full_dialog_text(translations, name, details=""):
    """Build translated (title, message) for an out-of-space failure."""
    values = translations or {}
    title = values.get("disk_full_title", DEFAULT_DISK_FULL_TITLE)
    template = values.get("disk_full_message", DEFAULT_DISK_FULL_MESSAGE)
    detail_text = str(details or "").strip() or "No space left on device."
    message = str(template).replace("{name}", str(name)).replace(
        "{details}", detail_text
    )
    return str(title), message
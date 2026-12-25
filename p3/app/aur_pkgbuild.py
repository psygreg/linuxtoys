"""Read AUR package PKGBUILDs directly from the AUR cgit raw source.

Nothing is cached: callers fetch on demand, and the raw file is requested
straight from aur.archlinux.org.
"""

import re
from urllib.parse import quote
from urllib.request import Request, urlopen

AUR_RAW_URL = "https://aur.archlinux.org/cgit/aur.git/plain/PKGBUILD?h={package}"
AUR_PKGBUILD_MAX_BYTES = 512 * 1024
AUR_PKGBUILD_TIMEOUT = 15
_PACKAGE_RE = re.compile(r"^[A-Za-z0-9@._+:-]+$")

_HIGHLIGHT_RE = re.compile(
    r"(?P<comment>#[^\n]*)"
    r"|(?P<string>\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*')"
    r"|(?P<variable>\$\{[^}\n]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\$[0-9@*#?$!-])"
    r"|(?P<assignment>^[ \t]*[A-Za-z_][A-Za-z0-9_]*(?=[ \t]*=(?!=)))"
    r"|(?P<function>^[ \t]*(?:function[ \t]+)?[A-Za-z_][A-Za-z0-9_]*[ \t]*\(\))"
    r"|(?P<number>(?<![\w.])\d+(?:\.\d+)?(?![\w.]))"
    r"|(?P<word>[A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_SHELL_KEYWORDS = frozenset(
    {
        "if", "then", "else", "elif", "fi", "for", "do", "done", "case", "esac",
        "while", "until", "in", "function", "select", "time", "coproc",
        "true", "false", "return", "exit", "cd", "echo", "printf", "eval",
        "exec", "export", "local", "readonly", "declare", "typeset", "source",
        "set", "unset", "shift", "trap", "read", "test",
    }
)


def highlight_spans(text):
    """Return (start, end, kind) spans for a PKGBUILD's bash-like syntax."""
    spans = []
    for match in _HIGHLIGHT_RE.finditer(text or ""):
        kind = match.lastgroup
        if kind == "word":
            if match.group() not in _SHELL_KEYWORDS:
                continue
            kind = "keyword"
        elif kind == "assignment":
            stripped = match.group().lstrip()
            start = match.start() + (len(match.group()) - len(stripped))
            spans.append((start, match.end(), "variable"))
            continue
        spans.append((match.start(), match.end(), kind))
    return spans


def is_aur_entry(entry):
    """Whether an app-page entry describes an AUR package."""
    if not isinstance(entry, dict):
        return False
    if str(entry.get("path", "") or "").startswith("aur://"):
        return True
    source = str(entry.get("appstream_source", "") or "").strip()
    if source == "aur":
        return True
    return str(entry.get("recommended_source", "") or "").strip() == "aur"


def package_name(entry):
    """Return the validated AUR package name for an entry, or None."""
    if not isinstance(entry, dict):
        return None
    package = ""
    path = str(entry.get("path", "") or "")
    if path.startswith("aur://"):
        package = path[len("aur://") :]
    if not package:
        value = entry.get("package-name")
        if isinstance(value, (list, tuple)):
            value = next((item for item in value if item), "")
        package = str(value or "").strip()
    if not package or not _PACKAGE_RE.match(package):
        return None
    return package


def fetch_pkgbuild(package):
    """Fetch a PKGBUILD's raw text from the AUR. Blocking: run in a worker."""
    if not isinstance(package, str) or not _PACKAGE_RE.match(package):
        raise ValueError(f"Invalid AUR package name: {package!r}")
    request = Request(
        AUR_RAW_URL.format(package=quote(package, safe="")),
        headers={"User-Agent": "LinuxToys-AUR-PKGBUILD"},
    )
    with urlopen(request, timeout=AUR_PKGBUILD_TIMEOUT) as response:
        data = response.read(AUR_PKGBUILD_MAX_BYTES + 1)
    if len(data) > AUR_PKGBUILD_MAX_BYTES:
        raise ValueError("PKGBUILD is too large to display")
    return data.decode("utf-8", errors="replace")

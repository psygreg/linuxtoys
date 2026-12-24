"""Read, repair and merge the generated LinuxToys Nix modules.

The Nix subsystem owns the generated ``linuxtoys*.nix`` files. Those files are
user-visible and may be edited by hand, truncated by an interrupted write or
left behind by an older release. A plain marker scan is not enough in those
cases: losing the markers must never lose the packages they describe.

This module therefore does two things:

* parse the module rather than only the markers, recovering every managed
  package from the package list (and, as a last resort, from the raw file);
* merge a freshly rendered module with the previous file, preserving imports,
  hand-written package expressions and unrelated top-level options.

``nix_module_cli.py`` is the small Bash bridge; the parser itself has no
application imports so it can also be used by ``nix_catalog``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

MANAGED_BEGIN = "# BEGIN LinuxToys managed packages"
MANAGED_END = "# END LinuxToys managed packages"

PACKAGE_PATHS = ("home.packages", "environment.systemPackages")
_ATTR = r"[A-Za-z_][A-Za-z0-9_'-]*"
_ATTR_RE = re.compile(rf"^{_ATTR}$")
_SIMPLE_PACKAGE_LINE = re.compile(
    rf"^[ \t]*pkgs\.({_ATTR})[ \t]*(?:#.*)?$", re.MULTILINE
)
_SIMPLE_PACKAGE_INNER = re.compile(rf"^(?:\s*pkgs\.{_ATTR}\s*)+$")
_MARKER_BEGIN_RE = re.compile(rf"(?m)^[ \t]*{re.escape(MANAGED_BEGIN)}[ \t]*$")
_MARKER_END_RE = re.compile(rf"(?m)^[ \t]*{re.escape(MANAGED_END)}[ \t]*$")
_BINDING_RE = re.compile(
    rf"^([A-Za-z_][A-Za-z0-9_'-]*(?:\.[A-Za-z_][A-Za-z0-9_'-]*)*)\s*="
)
_QUOTED_BINDING_RE = re.compile(r'^"([^"]+)"\s*=')
_WORD_CHAR = re.compile(r"[A-Za-z0-9_'-]")

# Generated bindings whose value is owned by the renderer. Anything else at
# the top level of the module is user configuration and is carried over.
_GENERATED_BINDINGS = {
    "imports",
    "nix.gc",
    "nix.package",
    "nix.settings.auto-optimise-store",
    "nix.settings.extra-experimental-features",
    "nixpkgs.config.allowUnfree",
    "programs.appimage.binfmt",
    "programs.appimage.enable",
    "services.flatpak.enable",
    "systemd.user.services.nix-gc.Service.ExecStart",
    "targets.genericLinux.gpu.enable",
}

# The renderer emits these only for hosts with genericLinux GPU support. Other
# platforms omit them, so merges must not carry stale copies back in.
_GENERATED_GPU_IMPORTS = frozenset(
    {
        "./linuxtoys-nvidia.nix",
        "linuxtoys-nvidia.nix",
        "./linuxtoys-gpu-offload.nix",
        "linuxtoys-gpu-offload.nix",
    }
)


@dataclass
class Binding:
    """One top-level binding inside the module body."""

    name: str
    start: int
    end: int
    text: str


@dataclass
class Module:
    """The parsed view of one generated Nix module."""

    text: str
    body_start: int = -1
    body_end: int = -1
    bindings: dict[str, Binding] = field(default_factory=dict)
    raw_statements: list[str] = field(default_factory=list)
    packages: list[str] = field(default_factory=list)
    user_package_lines: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    @property
    def parsed(self) -> bool:
        return self.body_start >= 0 and self.body_end > self.body_start

    @property
    def package_binding(self) -> Binding | None:
        for name in PACKAGE_PATHS:
            binding = self.bindings.get(name)
            if binding is not None:
                return binding
        return None

    @property
    def imports_binding(self) -> Binding | None:
        return self.bindings.get("imports")

    def is_generated_binding(self, name: str) -> bool:
        return name in _GENERATED_BINDINGS or name in PACKAGE_PATHS


def _skip_literal(text: str, index: int) -> int | None:
    """Return the index after a literal/comment starting at *index*.

    Only call this when the character really starts a comment or string.
    Nix indented strings are handled separately from double-quoted strings;
    interpolation contents are intentionally treated as literal text.
    """
    size = len(text)
    if text.startswith("#", index):
        end = text.find("\n", index)
        return size if end < 0 else end + 1
    if text.startswith("/*", index):
        depth = 1
        cursor = index + 2
        while cursor < size and depth:
            if text.startswith("/*", cursor):
                depth += 1
                cursor += 2
            elif text.startswith("*/", cursor):
                depth -= 1
                cursor += 2
            else:
                cursor += 1
        return cursor
    if text.startswith("''", index):
        cursor = index + 2
        while cursor < size:
            if text.startswith("'''", cursor):
                cursor += 3
            elif text.startswith("''", cursor):
                return cursor + 2
            else:
                cursor += 1
        return size
    if text[index] == '"':
        cursor = index + 1
        while cursor < size:
            char = text[cursor]
            if char == "\\":
                cursor += 2
            elif char == '"':
                return cursor + 1
            else:
                cursor += 1
        return size
    return None


def _starts_literal(text: str, index: int) -> bool:
    return (
        text.startswith("#", index)
        or text.startswith("/*", index)
        or text.startswith("''", index)
        or text[index] == '"'
    )


def _skip_trivia(text: str, index: int, end: int | None = None) -> int:
    """Skip whitespace and comments."""
    limit = len(text) if end is None else end
    while index < limit:
        if text[index].isspace():
            index += 1
            continue
        if _starts_literal(text, index) and text[index] != '"':
            index = _skip_literal(text, index) or index + 1
            continue
        break
    return index


def _matching(text: str, start: int) -> int:
    """Index of the delimiter closing the one at *start*, or -1."""
    pairs = {"{": "}", "[": "]", "(": ")"}
    stack: list[str] = []
    index = start
    size = len(text)
    while index < size:
        if _starts_literal(text, index):
            index = _skip_literal(text, index) or index + 1
            continue
        char = text[index]
        if char in pairs:
            stack.append(pairs[char])
        elif char in ")]}":
            if not stack or stack[-1] != char:
                return -1
            stack.pop()
            if not stack:
                return index
        index += 1
    return -1


def _keyword_at(text: str, index: int, word: str) -> bool:
    if not text.startswith(word, index):
        return False
    before = text[index - 1] if index > 0 else ""
    after = text[index + len(word)] if index + len(word) < len(text) else ""
    return (not before or not _WORD_CHAR.match(before)) and (
        not after or not _WORD_CHAR.match(after)
    )


def _find_body(text: str) -> tuple[int, int]:
    """Locate the module's outer attribute set, supporting ``let ... in``."""
    index = _skip_trivia(text, 0)
    if index >= len(text) or text[index] != "{":
        return (-1, -1)
    args_end = _matching(text, index)
    if args_end < 0:
        return (-1, -1)
    index = _skip_trivia(text, args_end + 1)
    if index >= len(text) or text[index] != ":":
        return (-1, -1)
    index = _skip_trivia(text, index + 1)
    if _keyword_at(text, index, "let"):
        let_depth = 1
        cursor = index + 3
        while cursor < len(text):
            if _starts_literal(text, cursor):
                cursor = _skip_literal(text, cursor) or cursor + 1
                continue
            if _keyword_at(text, cursor, "let"):
                let_depth += 1
                cursor += 3
                continue
            if _keyword_at(text, cursor, "in"):
                let_depth -= 1
                cursor += 2
                if let_depth == 0:
                    index = _skip_trivia(text, cursor)
                    break
                continue
            cursor += 1
    if index >= len(text) or text[index] != "{":
        return (-1, -1)
    end = _matching(text, index)
    return (index, end) if end > index else (-1, -1)


def _statements(text: str, body_start: int, body_end: int) -> list[tuple[int, int]]:
    """Split the body into top-level ``name = value;`` statements."""
    spans: list[tuple[int, int]] = []
    index = body_start + 1
    start = -1
    depth = 0
    let_depth = 0
    with_pending = 0
    assert_pending = 0
    while index < body_end:
        char = text[index]
        if start < 0:
            if char.isspace():
                index += 1
                continue
            if text.startswith("#", index) or text.startswith("/*", index):
                index = _skip_literal(text, index) or index + 1
                continue
            start = index
        if _starts_literal(text, index):
            index = _skip_literal(text, index) or index + 1
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and _keyword_at(text, index, "let"):
            let_depth += 1
            index += 3
            continue
        elif depth == 0 and let_depth > 0 and _keyword_at(text, index, "in"):
            let_depth -= 1
            index += 2
            continue
        elif depth == 0 and _keyword_at(text, index, "with"):
            with_pending += 1
            index += 4
            continue
        elif depth == 0 and _keyword_at(text, index, "assert"):
            assert_pending += 1
            index += 6
            continue
        elif char == ";" and depth == 0:
            if let_depth == 0 and with_pending > 0:
                with_pending -= 1
            elif let_depth == 0 and assert_pending > 0:
                assert_pending -= 1
            elif let_depth == 0:
                spans.append((start, index + 1))
                start = -1
        index += 1
    return spans


def _binding_name(statement: str) -> str:
    head = statement.lstrip()
    if head.startswith("inherit"):
        return ""
    match = _BINDING_RE.match(head) or _QUOTED_BINDING_RE.match(head)
    return match.group(1) if match else ""


def _list_inner(text: str, start: int, end: int) -> tuple[int, int] | None:
    """Return the span between the first top-level ``[`` and its ``]``."""
    index = start
    while index < end:
        if _starts_literal(text, index):
            index = _skip_literal(text, index) or index + 1
            continue
        if text[index] == "[":
            closing = _matching(text, index)
            if closing < 0 or closing > end:
                return None
            return (index + 1, closing)
        if text[index] == "=":
            index += 1
            continue
        index += 1
    return None


def _parse_imports(text: str, inner_start: int, inner_end: int) -> list[str]:
    imports: list[str] = []
    index = inner_start
    while index < inner_end:
        if _starts_literal(text, index):
            index = _skip_literal(text, index) or index + 1
            continue
        if text[index].isspace():
            index += 1
            continue
        start = index
        depth = 0
        while index < inner_end:
            if _starts_literal(text, index):
                index = _skip_literal(text, index) or index + 1
                continue
            char = text[index]
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth = max(0, depth - 1)
            elif char.isspace() and depth == 0:
                break
            index += 1
        token = text[start:index].strip()
        if token:
            imports.append(token)
    return imports


def _delimiter_delta(text: str) -> int:
    """Net delimiter balance of one line/segment, ignoring strings/comments."""
    depth = 0
    index = 0
    size = len(text)
    while index < size:
        if _starts_literal(text, index):
            index = _skip_literal(text, index) or index + 1
            continue
        char = text[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        index += 1
    return depth


def _parse_packages(
    text: str, inner_start: int, inner_end: int
) -> tuple[list[str], list[str]]:
    """Return ``(managed attrs, preserved non-package lines)``.

    Generated entries are one ``pkgs.attr`` per line. A compact list made only
    of those entries is accepted too. Anything else is user configuration and
    is preserved verbatim rather than guessed at.
    """
    inner = text[inner_start:inner_end]
    packages: list[str] = []
    user_lines: list[str] = []
    pending_depth = 0
    if _SIMPLE_PACKAGE_INNER.fullmatch(inner):
        for match in re.finditer(rf"pkgs\.({_ATTR})", inner):
            attr = match.group(1)
            if attr not in packages:
                packages.append(attr)
        return packages, user_lines
    for line in inner.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if pending_depth <= 0 and stripped in (MANAGED_BEGIN, MANAGED_END):
            continue
        if pending_depth <= 0:
            match = _SIMPLE_PACKAGE_LINE.match(line)
            if match:
                attr = match.group(1)
                if attr not in packages:
                    packages.append(attr)
                continue
        user_lines.append(line.rstrip())
        pending_depth = max(0, pending_depth + _delimiter_delta(line))
    return packages, user_lines


def parse(text: str) -> Module:
    """Parse one module, recovering packages without trusting the markers."""
    original = text
    if text.startswith("\ufeff"):
        # Preserve every offset while ignoring the byte-order mark.
        text = " " + text[1:]
    module = Module(text=original)
    body_start, body_end = _find_body(text)
    if body_start < 0:
        module.issues.append("module body not found")
        return module
    module.body_start = body_start
    module.body_end = body_end
    for start, end in _statements(text, body_start, body_end):
        statement = text[start:end]
        name = _binding_name(statement)
        if not name:
            module.raw_statements.append(statement)
            continue
        module.bindings[name] = Binding(
            name=name, start=start, end=end, text=statement
        )

    package_binding = module.package_binding
    if package_binding is None:
        module.issues.append("package list not found")
    else:
        span = _list_inner(text, package_binding.start, package_binding.end)
        if span is None:
            module.issues.append("package list is not a list")
        else:
            module.packages, module.user_package_lines = _parse_packages(
                text, span[0], span[1]
            )
            begin = _MARKER_BEGIN_RE.search(text, span[0], span[1])
            finish = _MARKER_END_RE.search(text, span[0], span[1])
            if begin is None or finish is None:
                module.issues.append("managed package markers are missing")
            elif finish.start() < begin.end():
                module.issues.append("managed package markers are disordered")
            elif _MARKER_BEGIN_RE.search(text, finish.end(), span[1]):
                module.issues.append("duplicate managed package markers")

    imports_binding = module.imports_binding
    if imports_binding is not None:
        span = _list_inner(text, imports_binding.start, imports_binding.end)
        if span is None:
            module.issues.append("imports is not a list")
        else:
            module.imports = _parse_imports(text, span[0], span[1])
    return module


_READ_PACKAGES_CACHE: dict[tuple[str, int, int], tuple[str, ...]] = {}


def read_packages(path: str | Path) -> list[str]:
    """Recover package attributes from a module path (never raises).

    The app page resolves the installed state of a Nix source on every open
    (and again on remap); parsing the generated module is the dominant cost.
    Cache the recovered attributes by (path, mtime, size) so repeated reads are
    free while any module write invalidates the entry automatically.
    """
    file_path = os.fspath(path)
    try:
        stat = os.stat(file_path)
    except OSError:
        return []
    key = (file_path, stat.st_mtime_ns, stat.st_size)
    cached = _READ_PACKAGES_CACHE.get(key)
    if cached is not None:
        return list(cached)
    try:
        text = Path(file_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    packages = tuple(salvage_packages(text))
    if len(_READ_PACKAGES_CACHE) >= 64:
        _READ_PACKAGES_CACHE.clear()
    _READ_PACKAGES_CACHE[key] = packages
    return list(packages)


def salvage_packages(text: str) -> list[str]:
    """Best-effort recovery of package attributes from any module text."""
    parsed = parse(text)
    if (
        parsed.parsed
        and parsed.package_binding is not None
        and parsed.packages
    ):
        return parsed.packages
    packages: list[str] = []
    begin = _MARKER_BEGIN_RE.search(text)
    finish = _MARKER_END_RE.search(text, begin.end() if begin else 0)
    candidates = (
        text[begin.end():finish.start()]
        if begin is not None and finish is not None and finish.start() >= begin.end()
        else text
    )
    for match in _SIMPLE_PACKAGE_LINE.finditer(candidates):
        attr = match.group(1)
        if attr not in packages:
            packages.append(attr)
    return packages


def _render_package_binding(
    attributes: list[str], user_lines: list[str], name: str
) -> str:
    lines = [f"{name} = [", MANAGED_BEGIN]
    seen: set[str] = set()
    for attr in attributes:
        if attr in seen or not _ATTR_RE.fullmatch(attr):
            continue
        seen.add(attr)
        lines.append(f"    pkgs.{attr}")
    lines.append(MANAGED_END)
    lines.extend(line for line in user_lines if line.strip())
    lines.append("  ];")
    return "\n".join(lines)


def salvage_imports(text: str) -> list[str]:
    """Recover imports from a truncated or otherwise unparsable module."""
    parsed = parse(text)
    if parsed.imports:
        return parsed.imports
    match = re.search(r"(?m)^[ \t]*imports[ \t]*=[ \t]*\[", text)
    if match:
        start = text.find("[", match.start())
        end = _matching(text, start) if start >= 0 else -1
        if end > start:
            tokens = _parse_imports(text, start + 1, end)
            if tokens:
                return _ordered_unique(tokens)
    return _ordered_unique(
        re.findall(r"\./[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.nix", text)
    )


def _ordered_unique(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def merge_module(rendered: str, existing: str) -> str:
    """Merge a freshly rendered module with the previous file.

    The rendered text is authoritative for generated bindings and the package
    list; the previous file contributes hand-written imports, non-package list
    entries and unrelated top-level options. Removed packages are not
    resurrected: the caller already read them with :func:`salvage_packages`.
    """
    rendered = repair_module(rendered)
    target = parse(rendered)
    if not target.parsed or target.package_binding is None:
        return rendered
    previous = parse(existing)
    previous_imports = (
        previous.imports if previous.parsed else salvage_imports(existing)
    )

    replacements: list[tuple[int, int, str]] = []

    # GPU imports are renderer-owned: hosts without genericLinux support omit
    # them, so stale ones from a prior misdetection must not be preserved.
    extra_imports = [
        item
        for item in previous_imports
        if item not in target.imports and item not in _GENERATED_GPU_IMPORTS
    ]
    if extra_imports:
        imports_binding = target.imports_binding
        merged_imports = _ordered_unique(target.imports + extra_imports)
        statement = "imports = [ " + " ".join(merged_imports) + " ];"
        if imports_binding is not None:
            replacements.append(
                (imports_binding.start, imports_binding.end, statement)
            )
        else:
            replacements.append(
                (
                    target.body_end,
                    target.body_end,
                    "  " + statement + "\n",
                )
            )

    if previous.user_package_lines:
        package_binding = target.package_binding
        statement = _render_package_binding(
            target.packages,
            previous.user_package_lines,
            package_binding.name,
        )
        replacements.append(
            (package_binding.start, package_binding.end, statement)
        )

    preserved: list[str] = []
    for name, binding in previous.bindings.items():
        if name in target.bindings or target.is_generated_binding(name):
            continue
        text = binding.text.rstrip()
        if text and text not in preserved:
            preserved.append(text)
    for text in previous.raw_statements:
        text = text.rstrip()
        if text and text not in preserved:
            preserved.append(text)
    if preserved:
        block = "\n" + "\n".join("  " + item for item in preserved) + "\n"
        replacements.append((target.body_end, target.body_end, block))

    merged = rendered
    for start, end, replacement in sorted(
        replacements, key=lambda item: (item[0], item[1]), reverse=True
    ):
        merged = merged[:start] + replacement + merged[end:]
    return merged


def repair_module(text: str) -> str:
    """Normalize markers and package placement while preserving everything."""
    parsed = parse(text)
    if not parsed.parsed or parsed.package_binding is None:
        return text
    binding = parsed.package_binding
    statement = _render_package_binding(
        parsed.packages, parsed.user_package_lines, binding.name
    )
    return text[:binding.start] + statement + text[binding.end:]

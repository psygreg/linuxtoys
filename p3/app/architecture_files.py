"""Read-only payload inspection before privilege, integration or replacement.

Only installed metadata tools are used. Downloaded executables are never run.
Archive members are inspected without extracting them to the filesystem.
Payload-sized metadata-tool output (dpkg-deb --fsys-tarfile, rpm2cpio and
bsdtar -cf - stream the decompressed payload itself) is consumed
incrementally from a bounded reader: decompressed payloads are never
buffered whole in memory and never written to disk.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import gzip
import lzma
import os
import re
import selectors
import subprocess
import tarfile
import threading
import time
from pathlib import Path, PurePosixPath
import struct
import zipfile
from typing import BinaryIO, Iterable, Protocol

from .architecture import (
    ArchitectureError,
    LABELS,
    asset_architectures,
    canonical_package_architecture,
    host,
    normalize,
    require_native,
)

try:  # Python 3.14+ carries a stdlib zstd; 3.12/3.13 fall back to the CLI.
    from compression import zstd as _stdlib_zstd
except ImportError:  # pragma: no cover - version-dependent
    _stdlib_zstd = None

MAX_BYTES = 4 * 1024**3
MAX_MEMBERS = 100_000
# JetBrains Toolbox nests a ~93 MiB jetbrainsd.tar.gz; keep bounded headroom.
MAX_NESTED_BYTES = 128 * 1024**2
_MACHO_MAGIC = (
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xce",
)
# Java class files use CAFEBABE, the same lead bytes as a big-endian Mach-O
# universal (fat) binary. The class-file minor/major version and first
# constant-pool tag distinguish the formats (JVMS 4.1/4.4).
_JAVA_CLASS_MAGIC = b"\xca\xfe\xba\xbe"
_JAVA_CONSTANT_TAGS = frozenset(
    {1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 15, 16, 17, 18, 19, 20}
)
# AppleSingle/AppleDouble resource-fork metadata (macOS archive sidecars such
# as ._libXss.so.1) is filesystem bookkeeping, not native code.
_APPLE_METADATA_MAGIC = (b"\x00\x05\x16\x07", b"\x00\x05\x16\x00")
_PE_HEADER_LIMIT = 1024 * 1024  # 1 MiB bounded read cap for PE parsing

_TOOL_TIMEOUT = 60.0
_TOOL_CHUNK = 1024**2
_METADATA_LIMIT = 256 * 1024**2
_METADATA_LIMIT_MESSAGE = "Metadata tool output exceeds 256 MiB inspection limit"
_PAYLOAD_LIMIT_MESSAGE = "Payload tool output exceeds the archive inspection limit"
# MakeResolveDeb emits these x86-only packages (both main and -data are
# Architecture: amd64); their multi-GiB payloads exceed archive bounds.
_RESOLVE_DEB_PACKAGES = frozenset(
    {
        "davinci-resolve",
        "davinci-resolve-data",
        "davinci-resolve-studio",
        "davinci-resolve-studio-data",
    }
)
_NATIVE_SUFFIXES = (
    ".so",
    ".dll",
    ".dylib",
    ".exe",
    ".node",
    ".a",
    ".o",
    ".obj",
    ".pyd",
)
# ELF SONAME version components start with a digit (libfoo.so.1,
# libc.so.6.0.0, libcrypto.so.1.1.1w). Checksum/signature sidecars such as
# libskiko-linux-x64.so.sha256 only share the ".so." infix and must stay data.
_VERSIONED_SHARED_OBJECT = re.compile(r"\.so(?:\.\d[A-Za-z0-9]*)+$")


@dataclass
class Payload:
    architectures: set[str] = field(default_factory=set)
    members: int = 0
    expanded_bytes: int = 0
    # Set for the `guest` content kind: the package legitimately embeds
    # foreign-platform binaries (VM guest assets, multi-platform prebuilds)
    # as declared inert data; only this ISA's ELFs remain payload evidence.
    guest_isa: str | None = None
    # True when a declared guest walk tolerated foreign-platform content
    # (Windows/macOS binaries, other-ISA or unqualified ELFs). An
    # all/noarch package must stay free of it: independent metadata
    # conflicts with any native payload, declared or not.
    foreign_binaries: bool = False


class _Readable(Protocol):
    """Blocking full-read stream consumed by the payload inspectors."""

    def read(self, size: int = -1) -> bytes: ...


class _ToolStream:
    """Bounded blocking reader over a metadata tool's stdout.

    Every read enforces the shared deadline and an output bound: the
    metadata cap for buffered queries (`_run`), or the payload-level
    archive bound for tools that stream the decompressed payload itself
    (dpkg-deb --fsys-tarfile, rpm2cpio, bsdtar -cf -). The tool is killed
    as soon as the stream is abandoned or a bound is exceeded.
    """

    def __init__(self, args: list[str], *, limit: int, limit_message: str) -> None:
        self._args = args
        self._limit = limit
        self._limit_message = limit_message
        self._total = 0
        self._selector: selectors.BaseSelector | None = None
        try:
            self._process = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ArchitectureError(
                f"Cannot inspect payload using {args[0]}; a native metadata tool is required"
            ) from error
        self._deadline = time.monotonic() + _TOOL_TIMEOUT
        try:
            self._selector = selectors.DefaultSelector()
            self._selector.register(self._process.stdout, selectors.EVENT_READ)
        except OSError as error:
            self._shutdown()
            raise ArchitectureError(
                f"Cannot inspect payload using {args[0]}; a native metadata tool is required"
            ) from error

    def read(self, size: int = -1) -> bytes:
        """Return exactly `size` bytes unless the tool's output ends first."""
        chunks: list[bytes] = []
        pending = None if size is None or size < 0 else size
        while pending is None or pending > 0:
            chunk = self._pull(
                _TOOL_CHUNK if pending is None else min(pending, _TOOL_CHUNK)
            )
            if not chunk:
                break
            chunks.append(chunk)
            if pending is not None:
                pending -= len(chunk)
        return b"".join(chunks)

    def tell(self) -> int:
        return self._total

    def finish(self) -> None:
        """Consume the tool's remaining output and require a clean exit."""
        try:
            while self._pull(_TOOL_CHUNK):
                pass
            if self._process.wait(
                timeout=max(0.1, self._deadline - time.monotonic())
            ):
                raise ArchitectureError(
                    f"{self._args[0]} could not inspect the payload"
                )
        except subprocess.TimeoutExpired as error:
            raise ArchitectureError(
                f"{self._args[0]} could not inspect the payload"
            ) from error
        finally:
            self._shutdown()

    def _pull(self, size: int) -> bytes:
        while True:
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise ArchitectureError("Payload inspection timed out")
            if not self._selector.select(min(remaining, 1)):
                continue
            try:
                chunk = os.read(self._process.stdout.fileno(), size)
            except OSError as error:
                raise ArchitectureError(
                    f"Cannot inspect payload using {self._args[0]}; a native metadata tool is required"
                ) from error
            if not chunk:
                return b""
            self._total += len(chunk)
            if self._total > self._limit:
                raise ArchitectureError(self._limit_message)
            return chunk

    def _shutdown(self) -> None:
        if self._selector is not None:
            self._selector.close()
            self._selector = None
        if self._process.poll() is None:
            self._process.kill()
        self._process.wait()
        self._process.stdout.close()

    def __enter__(self) -> _ToolStream:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._shutdown()


def _run(args: list[str]) -> bytes:
    """Bound small metadata-tool output and time without executing downloaded code."""
    try:
        with _ToolStream(
            args, limit=_METADATA_LIMIT, limit_message=_METADATA_LIMIT_MESSAGE
        ) as stream:
            data = stream.read(-1)
            stream.finish()
        return data
    except (OSError, subprocess.SubprocessError) as error:
        raise ArchitectureError(
            f"Cannot inspect payload using {args[0]}; a native metadata tool is required"
        ) from error


def _payload_stream(args: list[str]) -> _ToolStream:
    """Open a payload-sized metadata tool under the archive-level output bound.

    dpkg-deb --fsys-tarfile, rpm2cpio and bsdtar -cf - emit the decompressed
    payload itself, which the archive inspectors account under MAX_BYTES;
    the metadata cap would falsely refuse legitimate large packages
    (e.g. Electron .debs decompressing well past 256 MiB).
    """
    return _ToolStream(args, limit=MAX_BYTES, limit_message=_PAYLOAD_LIMIT_MESSAGE)


def _zstd_member_decode(name: str, data: bytes) -> bytes:
    """Decode one zstd-compressed member, bounded, for content inspection.

    Python 3.14+ carries a stdlib decoder; older runtimes fall back to the
    installed `zstd` decoder CLI — the same native-decoder dependency the
    .pkg.tar.zst route relies on through bsdtar. Without either decoder the
    member stays an unqualified refusal. Decompression is output-bounded
    and the decoder never executes the payload.
    """
    if _stdlib_zstd is not None:
        # Concatenated frames are legitimate zstd content (Blender writes
        # .blend documents as a frame per block); every frame must decode
        # completely and anything undecodable stays a refusal.
        decoded = bytearray()
        rest = data
        while rest:
            decoder = _stdlib_zstd.ZstdDecompressor()
            try:
                decoded += decoder.decompress(rest, max_length=MAX_NESTED_BYTES + 1)
            except _stdlib_zstd.ZstdError as error:
                raise ArchitectureError(f"Invalid compressed member: {name}") from error
            if len(decoded) > MAX_NESTED_BYTES:
                raise ArchitectureError("Decompressed member inspection limit exceeded")
            if not decoder.eof:
                raise ArchitectureError(
                    f"Truncated or multiple nested zstd streams: {name}"
                )
            rest = decoder.unused_data
        return bytes(decoded)
    try:
        process = subprocess.Popen(
            ["zstd", "-dc"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ArchitectureError(
            f"Unqualified native/compressed archive: {name}"
        ) from error

    # The compressed member is at most MAX_NESTED_BYTES (enforced by the
    # caller), but its decompressed output is not: read it back through a
    # bounded selector loop while a feeder thread keeps the decoder's stdin
    # full, so neither pipe can deadlock the other.
    decoded = bytearray()

    def _feed() -> None:
        try:
            process.stdin.write(data)
            process.stdin.close()
        except (OSError, ValueError):
            pass  # the decoder died on a bad frame; the read side reports it

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()
    selector: selectors.BaseSelector | None = None
    deadline = time.monotonic() + _TOOL_TIMEOUT
    try:
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ArchitectureError("Payload inspection timed out")
            if not selector.select(min(remaining, 1)):
                continue
            chunk = os.read(process.stdout.fileno(), _TOOL_CHUNK)
            if not chunk:
                break
            decoded += chunk
            if len(decoded) > MAX_NESTED_BYTES:
                raise ArchitectureError(
                    "Decompressed member inspection limit exceeded"
                )
        try:
            exited = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as error:
            raise ArchitectureError("Payload inspection timed out") from error
        if exited != 0:
            raise ArchitectureError(f"Invalid compressed member: {name}")
    finally:
        if selector is not None:
            selector.close()
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()
    return bytes(decoded)


def _elf(header: bytes) -> str | None:
    if not header.startswith(b"\x7fELF"):
        return None
    if len(header) < 20 or header[4] != 2 or header[5] not in (1, 2):
        raise ArchitectureError("Unsupported or malformed ELF class/byte order")
    machine = struct.unpack("<H" if header[5] == 1 else ">H", header[18:20])[0]
    for arch, labels in LABELS.items():
        if machine == labels.elf_machine:
            return arch.value
    raise ArchitectureError(f"Unsupported ELF machine: {machine}")


def _java_class(header: bytes) -> bool:
    """Recognize portable JVM bytecode despite its shared Mach-O fat magic.

    A class file's major version is at least 45 (JDK 1.1) and its constant
    pool starts with a defined tag; a big-endian fat Mach-O carries its small
    architecture count in those bytes instead, so ordinary fat binaries stay
    on the foreign-binary refusal path. Class files are recognized by content,
    not suffix: build tools also ship renamed class data such as Kotlin's
    ``DebugProbesKt.bin`` marker.
    """
    if len(header) < 11 or header[:4] != _JAVA_CLASS_MAGIC:
        return False
    major = struct.unpack(">H", header[6:8])[0]
    pool_count = struct.unpack(">H", header[8:10])[0]
    return (
        45 <= major <= 100
        and pool_count >= 1
        and header[10] in _JAVA_CONSTANT_TAGS
    )


def _read_to(data: bytearray, handle: _Readable, target: int, limit: int) -> bool:
    """Fill data from handle up to target bytes without reading past limit."""
    if target > limit:
        return False
    while len(data) < target:
        chunk = handle.read(min(target - len(data), limit - len(data)))
        if not chunk:
            return False
        data.extend(chunk)
    return True


def _dotnet_assembly(header: bytes, handle: _Readable) -> bool:
    """Detect IL-only .NET PE assemblies, which are portable runtime bytecode."""
    if len(header) < 64 or not header.startswith(b"MZ"):
        return False

    pe_offset = struct.unpack("<I", header[0x3C:0x40])[0]
    if pe_offset < 4 or pe_offset > _PE_HEADER_LIMIT - 24:
        return False

    data = bytearray(header)
    if not _read_to(data, handle, pe_offset + 24, _PE_HEADER_LIMIT):
        return False
    if data[pe_offset:pe_offset + 4] != b"PE\x00\x00":
        return False

    number_of_sections = struct.unpack("<H", data[pe_offset + 6:pe_offset + 8])[0]
    optional_header_size = struct.unpack("<H", data[pe_offset + 20:pe_offset + 22])[0]
    if number_of_sections == 0 or optional_header_size < 2:
        return False

    optional_offset = pe_offset + 24
    section_offset = optional_offset + optional_header_size
    table_end = section_offset + number_of_sections * 40
    if not _read_to(data, handle, table_end, _PE_HEADER_LIMIT):
        return False

    optional_magic = struct.unpack("<H", data[optional_offset:optional_offset + 2])[0]
    if optional_magic == 0x10B:  # PE32
        rva_count_offset = optional_offset + 92
        directories_offset = optional_offset + 96
    elif optional_magic == 0x20B:  # PE32+
        rva_count_offset = optional_offset + 108
        directories_offset = optional_offset + 112
    else:
        return False

    if rva_count_offset + 4 > section_offset:
        return False
    rva_count = struct.unpack("<I", data[rva_count_offset:rva_count_offset + 4])[0]
    if rva_count <= 14:
        return False
    if directories_offset + 14 * 8 + 8 > section_offset:
        return False

    cli_rva, cli_size = struct.unpack(
        "<II", data[directories_offset + 14 * 8:directories_offset + 14 * 8 + 8]
    )
    if cli_rva == 0 or cli_size < 20:
        return False

    cli_offset = None
    for i in range(number_of_sections):
        section_header = data[section_offset + i * 40 : section_offset + (i + 1) * 40]
        vs, va, rs, ro = struct.unpack("<IIII", section_header[8:24])
        if va <= cli_rva < va + max(vs, rs):
            delta = cli_rva - va
            if delta + 20 > rs:
                return False
            cli_offset = ro + delta
            break

    if cli_offset is None or cli_offset + 20 > _PE_HEADER_LIMIT:
        return False
    if not _read_to(data, handle, cli_offset + 20, _PE_HEADER_LIMIT):
        return False

    flags = struct.unpack("<I", data[cli_offset + 16:cli_offset + 20])[0]
    # Reject native entrypoints and 32-bit-only images; keep portable IL-only.
    return bool(flags & 0x1) and not (flags & 0x2 or flags & 0x10)


def _member(
    name: str, size: int, handle: _Readable | None, payload: Payload, depth: int = 0
) -> None:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name:
        raise ArchitectureError(f"Unsafe archive member: {name}")
    payload.members += 1
    payload.expanded_bytes += size
    if payload.members > MAX_MEMBERS or payload.expanded_bytes > MAX_BYTES:
        raise ArchitectureError("Archive inspection limit exceeded")
    if handle is None:
        return
    header = handle.read(64)
    if header.startswith(b"\x7fELF"):
        try:
            arch = _elf(header)
        except ArchitectureError:
            if payload.guest_isa is None:
                raise
            # Unqualified 32-bit class/machine inside a declared guest
            # payload: an inert foreign-platform prebuild.
            payload.foreign_binaries = True
            return
        if payload.guest_isa is not None and arch != payload.guest_isa:
            # Other-ISA ELF inside a declared guest payload: inert data.
            payload.foreign_binaries = True
            return
        payload.architectures.add(arch)
    elif _java_class(header):
        # JVM bytecode is portable data interpreted by a runtime, not native
        # code for a foreign platform, so it neither qualifies nor refuses.
        pass
    elif _dotnet_assembly(header, handle):
        # Managed .NET assemblies are PE containers for portable IL bytecode
        # interpreted by a runtime, not native code for a foreign platform.
        pass
    elif header.startswith(_APPLE_METADATA_MAGIC):
        # macOS resource-fork sidecars are metadata even when their name
        # carries a native suffix (._libXss.so.1).
        pass
    elif payload.guest_isa is not None and (
        header[:2] == b"MZ" or header[:4] in _MACHO_MAGIC
    ):
        # Declared Windows/macOS guest asset: inert data on the Linux host.
        payload.foreign_binaries = True
        return
    elif header[:2] == b"MZ" or header[:4] in _MACHO_MAGIC:
        raise ArchitectureError(f"Non-Linux binary in payload: {name}")
    elif header.startswith(b"!<arch>\n"):
        # A Unix static library is a container of relocatable objects that
        # carry real machine evidence: walk it with the shared member policy
        # instead of refusing it (application tarballs legitimately ship
        # libpython*.a next to their .so files).
        if depth >= 2:
            raise ArchitectureError(f"Cannot safely inspect nested archive: {name}")
        _ar_members(name, handle, payload, depth + 1, header)
        return
    elif name.lower().endswith(_NATIVE_SUFFIXES) or re_shared_object(name):
        raise ArchitectureError(f"Unknown native binary format: {name}")
    if header.startswith(
        (
            b"PK\x03\x04",
            b"PK\x05\x06",
            b"\x1f\x8b",
            b"\xfd7zXZ\x00",
            b"\x28\xb5\x2f\xfd",
        )
    ) or name.lower().endswith(
        (".tar", ".tar.gz", ".tar.xz", ".tgz", ".zip", ".whl", ".jar", ".egg")
    ):
        if depth >= 2 or size > MAX_NESTED_BYTES:
            raise ArchitectureError(f"Cannot safely inspect nested archive: {name}")
        data = header + handle.read(MAX_NESTED_BYTES + 1)
        if len(data) > MAX_NESTED_BYTES:
            raise ArchitectureError("Nested archive inspection limit exceeded")
        decoded: bytes | None = None
        if header.startswith(b"\x28\xb5\x2f\xfd"):
            # zstd members (a .blend brush asset, a .tar.zst) decode through
            # the installed decoder and their decompressed contents are
            # judged like any other member, exactly like the gzip/xz ones.
            decoded = _zstd_member_decode(name, data)
        elif header.startswith((b"\x1f\x8b", b"\xfd7zXZ\x00")):
            # Debian packages routinely contain individually compressed manpages,
            # not tarballs. Inspect their bounded decompressed contents too.
            try:
                if header.startswith(b"\x1f\x8b"):
                    with gzip.open(io.BytesIO(data), "rb") as compressed:
                        decoded = compressed.read(MAX_NESTED_BYTES + 1)
                else:
                    decoder = lzma.LZMADecompressor(memlimit=MAX_NESTED_BYTES)
                    decoded = decoder.decompress(data, max_length=MAX_NESTED_BYTES + 1)
                    if not decoder.eof or decoder.unused_data:
                        raise ArchitectureError(
                            "Truncated or multiple nested xz streams"
                        )
            except (OSError, EOFError, lzma.LZMAError) as error:
                raise ArchitectureError(f"Invalid compressed member: {name}") from error
            if len(decoded) > MAX_NESTED_BYTES:
                raise ArchitectureError("Decompressed member inspection limit exceeded")
        if decoded is not None:
            if tarfile.is_tarfile(io.BytesIO(decoded)):
                _archive(io.BytesIO(decoded), payload, depth + 1)
            else:
                inner_name = str(PurePosixPath(name).with_suffix(""))
                _member(
                    inner_name, len(decoded), io.BytesIO(decoded), payload, depth + 1
                )
        else:
            _archive(io.BytesIO(data), payload, depth + 1)


def re_shared_object(name: str) -> bool:
    """Recognize versioned shared objects, not their data sidecars.

    A versioned library ends in ``.so.<version components>`` whose components
    start with a digit (``libfoo.so.1``, ``libc.so.6.0.0``, OpenSSL-style
    ``libcrypto.so.1.1.1w``). Checksum/signature files such as
    ``libskiko-linux-x64.so.sha256`` or ``libcrypt.so.2.hmac`` merely contain
    ``.so.`` and are payload data, so they must not be refused as native code.
    """
    return (
        _VERSIONED_SHARED_OBJECT.search(PurePosixPath(name).name.lower())
        is not None
    )


def _ar_text_name(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ArchitectureError("Malformed ar member name") from error
    if not text:
        raise ArchitectureError("Malformed ar member name")
    return text


def _ar_members(
    name: str, handle: _Readable, payload: Payload, depth: int, header: bytes
) -> None:
    """Walk a Unix `ar` archive (static library) with the shared member policy.

    Every regular member is judged by `_member` exactly like a top-level
    file: ELF members add machine evidence, foreign-platform and malformed
    ones follow the same guest/refusal rules as anywhere else. The symbol
    index and long-name table members (`/`, `//`, `/SYM64/`, `__.SYMDEF*`)
    are archive metadata, and members in formats without machine evidence
    (LTO bitcode) neither qualify nor refuse — the payload verdict still
    requires native evidence from the archive elsewhere. Data is consumed
    sequentially and never buffered whole: `header` is the 64 bytes
    `_member` already read (the magic plus the first member header's lead),
    so non-seekable streams stay aligned.
    """
    buffer = bytearray(header[8:])
    long_names = b""
    while True:
        while len(buffer) < 60:
            chunk = handle.read(60 - len(buffer))
            if not chunk:
                break
            buffer += chunk
        if not buffer:
            return
        if len(buffer) < 60 or not buffer.endswith(b"`\n"):
            raise ArchitectureError(f"Malformed ar archive: {name}")
        member_header = bytes(buffer[:60])
        buffer.clear()
        size_field = member_header[48:58].strip()
        if not size_field.isdigit():
            raise ArchitectureError(f"Malformed ar archive: {name}")
        size = int(size_field)
        slice_stream = _CpioSlice(handle, size)
        raw = member_header[:16]
        member_name: str | None = None
        is_name_table = False
        if raw.startswith(b"#1/"):
            # BSD dialect: the name length follows the marker, and the name
            # itself is the member data's first bytes.
            digits = raw[3:].split(b" ", 1)[0]
            if not digits.isdigit():
                raise ArchitectureError(f"Malformed ar archive: {name}")
            embedded = slice_stream.read(int(digits))
            if len(embedded) < int(digits):
                raise ArchitectureError(f"Truncated ar member: {name}")
            member_name = _ar_text_name(embedded.rstrip(b"\x00"))
            size -= len(embedded)
        else:
            field = raw.split(b" ", 1)[0]
            if field in (b"/", b"/SYM64/", b"__.SYMDEF", b"__.SYMDEF64"):
                pass
            elif field == b"//":
                is_name_table = True
            elif field == b"__.SYMDEF SORTED":
                pass
            elif field.startswith(b"/"):
                if not field[1:].isdigit():
                    raise ArchitectureError(f"Malformed ar archive: {name}")
                entry = long_names[int(field[1:]):]
                member_name = _ar_text_name(entry.split(b"\n", 1)[0].rstrip(b"/"))
            else:
                member_name = _ar_text_name(
                    field[:-1] if field.endswith(b"/") else field
                )
        if member_name is None:
            # Symbol index / long-name metadata: archive bookkeeping, not
            # payload. The name table is retained for /offset references.
            data = bytearray()
            while True:
                chunk = slice_stream.read(_TOOL_CHUNK)
                if not chunk:
                    break
                data += chunk
                if len(data) > MAX_NESTED_BYTES:
                    raise ArchitectureError(
                        f"ar long-name table exceeds inspection limit: {name}"
                    )
            if is_name_table:
                long_names = bytes(data)
            label = name
        else:
            label = f"{name}/{member_name}"
            _member(label, size, slice_stream, payload, depth)
        # Drain whatever the member policy did not read and require the
        # declared size to have existed, keeping the stream aligned.
        while slice_stream.read(_TOOL_CHUNK):
            pass
        if slice_stream.truncated:
            raise ArchitectureError(f"Truncated ar member: {label}")
        if size % 2 and not handle.read(1):
            raise ArchitectureError(f"Truncated ar archive: {name}")


def _zip_metadata_limit(handle: BinaryIO) -> None:
    """Bound central-directory allocation before zipfile constructs its member list."""
    handle.seek(0, 2)
    size = handle.tell()
    handle.seek(max(0, size - 65557))
    tail = handle.read(65557)
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < 22:
        raise ArchitectureError("Missing ZIP directory metadata")
    fields = struct.unpack("<4s4H2LH", tail[offset : offset + 22])
    if fields[1] or fields[2] or fields[4] == 65535:
        raise ArchitectureError("Multivolume/ZIP64 inspection is not qualified")
    if fields[4] > MAX_MEMBERS or fields[5] > 32 * 1024**2:
        raise ArchitectureError("ZIP directory exceeds inspection limit")
    if offset + 22 + fields[7] != len(tail):
        raise ArchitectureError("Conflicting ZIP directory metadata")
    handle.seek(0)


def _link_escapes(name: str, target: str, *, symlink: bool) -> bool:
    """Return True when a declared link target leaves the archive root.

    Symlink targets resolve relative to the link's own directory, while
    hard-link targets are archive-root paths. Lexical normalization permits
    internal parent-relative links (JRE legal files use ``../java.base/...``)
    and still refuses any target that walks above the extraction root.
    """
    path = PurePosixPath(target)
    if path.is_absolute():
        return True
    base = PurePosixPath(name).parent if symlink else PurePosixPath()
    depth = 0
    for part in (base / path).parts:
        if part in ("", "."):
            continue
        if part == "..":
            depth -= 1
            if depth < 0:
                return True
        else:
            depth += 1
    return False


def _tar_members(
    archive: tarfile.TarFile, payload: Payload, depth: int = 0,
    package_manager: bool = False,
) -> None:
    """Apply the shared member policy to a sequentially iterated tar.

    `package_manager` marks the outer payload of a deb/rpm/Arch package
    file: its members are unpacked at the filesystem root by the native
    package manager, which resolves declared link targets itself. Absolute
    and parent-relative targets are standard packaging there (an /usr/bin
    launcher symlink, a ../lib relative doc link), and the inspection never
    extracts anything itself. This application unpacks only the plain
    tarball route (pkg_tarball), where a link target that normalizes outside
    the extraction root stays a real hazard and is refused.
    """
    for member in archive:
        if member.issym() or member.islnk():
            if not package_manager and _link_escapes(
                member.name, member.linkname, symlink=member.issym()
            ):
                raise ArchitectureError(f"Unsafe archive link: {member.name}")
        elif not member.isfile() and not member.isdir():
            raise ArchitectureError(f"Unsupported archive member: {member.name}")
        stream = archive.extractfile(member) if member.isfile() else None
        _member(member.name, member.size, stream, payload, depth)


def _tar_stream(
    handle: _Readable, payload: Payload, depth: int = 0,
    package_manager: bool = False,
) -> None:
    """Inspect an uncompressed tar streamed by a payload-sized metadata tool.

    Streaming mode consumes the tool's output incrementally: members the
    policy does not read are drained through the bounded reader, so the
    decompressed payload is never buffered whole and nothing is extracted.
    """
    try:
        with tarfile.open(fileobj=handle, mode="r|") as archive:
            _tar_members(archive, payload, depth, package_manager)
    except (OSError, EOFError, ValueError, tarfile.TarError) as error:
        if isinstance(error, ArchitectureError):
            raise
        raise ArchitectureError("Cannot inspect archive payload") from error


def _archive(
    handle: BinaryIO, payload: Payload, depth: int = 0,
    package_manager: bool = False,
) -> None:
    try:
        if zipfile.is_zipfile(handle):
            _zip_metadata_limit(handle)
            with zipfile.ZipFile(handle) as archive:
                for member in archive.infolist():
                    with archive.open(member) as stream:
                        _member(
                            member.filename, member.file_size, stream, payload, depth
                        )
        else:
            handle.seek(0)
            with tarfile.open(fileobj=handle, mode="r:*") as archive:
                _tar_members(archive, payload, depth, package_manager)
    except (
        OSError,
        EOFError,
        ValueError,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as error:
        if isinstance(error, ArchitectureError):
            raise
        raise ArchitectureError("Cannot inspect archive payload") from error


class _CpioSlice:
    """Bounded forward reader over one cpio member's data region."""

    def __init__(self, handle: _Readable, size: int) -> None:
        self._handle = handle
        self._left = size
        self._pos = 0
        self.truncated = False

    def read(self, size: int = -1) -> bytes:
        want = self._left if size is None or size < 0 else min(size, self._left)
        chunks: list[bytes] = []
        while want > 0:
            chunk = self._handle.read(want)
            if not chunk:
                self.truncated = True
                break
            chunks.append(chunk)
            want -= len(chunk)
        data = b"".join(chunks)
        self._pos += len(data)
        self._left -= len(data)
        return data

    def tell(self) -> int:
        return self._pos


def _discard(handle: _Readable, count: int) -> bool:
    """Drain `count` bytes from a non-seekable stream; True when it ends early."""
    while count > 0:
        chunk = handle.read(min(count, _TOOL_CHUNK))
        if not chunk:
            return True
        count -= len(chunk)
    return False


def _cpio(handle: _Readable, payload: Payload) -> None:
    """Inspect rpm2cpio's newc format without extracting files or executing hooks.

    The decompressed cpio stream is consumed incrementally from the bounded
    tool reader: member data is read only as far as the member policy needs
    and the rest is discarded in place.
    """
    while True:
        header = handle.read(110)
        if len(header) < 110:
            raise ArchitectureError("Incomplete RPM archive")
        if header[:6] not in (b"070701", b"070702"):
            raise ArchitectureError("Unsupported RPM payload archive")
        try:
            size = int(header[54:62], 16)
            namesize = int(header[94:102], 16)
            mode = int(header[14:22], 16)
        except ValueError as error:
            raise ArchitectureError("Invalid RPM archive metadata") from error
        if namesize < 1:
            raise ArchitectureError("Truncated RPM member name")
        raw_name = handle.read(namesize)
        if len(raw_name) < namesize:
            raise ArchitectureError("Truncated RPM member name")
        name = raw_name[:-1].decode("utf-8", errors="strict")
        if _discard(handle, (-(110 + namesize)) % 4):
            raise ArchitectureError("Incomplete RPM archive")
        if name == "TRAILER!!!":
            return
        skip = size
        if mode & 0o170000 == 0o100000:
            slice_stream = _CpioSlice(handle, size)
            _member(name, size, slice_stream, payload)
            if slice_stream.truncated:
                raise ArchitectureError("Truncated RPM payload")
            skip = size - slice_stream.tell()
        # The data region starts 4-aligned, so its padding is -size % 4.
        if _discard(handle, skip + (-(size) % 4)):
            raise ArchitectureError("Truncated RPM payload")


# A .flatpak single-file bundle is an ostree static delta from the empty
# tree to the deployed commit; its superblock metadata dictionary names the
# exact ref (kind/id/arch/branch) the install deploys, and build-bundle
# writes a readable format header as the first entry ("flatpak": uint32
# 0xe5890001). GLib (a hard dependency through PyGObject) parses the
# variant exactly as libflatpak does; the bundle contents are
# content-addressed ostree objects whose integrity and path safety are
# flatpak/ostree's own at deployment, so the ref carries the architecture
# evidence and no ELF walk is due here. Anything unreadable or structurally
# unsound is refused fail-closed.
#
# This is ostree's OSTREE_STATIC_DELTA_SUPERBLOCK_FORMAT:
#   "(a{sv}tayay" + OSTREE_COMMIT_GVARIANT_STRING + "aya(uayttay)a(yaytt))"
# with OSTREE_COMMIT_GVARIANT_STRING = "(a{sv}aya(say)sstayay)". It must
# stay byte-identical to the format libflatpak's flatpak_bundle_load
# parses; an invalid type string makes GLib's checked build return NULL
# before any bytes are read.
_FLATPAK_SUPERBLOCK_TYPE = (
    "(a{sv}tayay(a{sv}aya(say)sstayay)aya(uayttay)a(yaytt))"
)
_FLATPAK_BUNDLE_MAGIC = 0xE5890001


def flatpak_bundle_ref(file: Path) -> str:
    """Return the ref string a .flatpak single-file bundle deploys for.

    The ref is "kind/id/arch/branch"; callers take the segment they need.
    """
    try:
        from gi.repository import GLib

        # Validate before construction: a checked GLib build asserts and
        # returns NULL here, which would surface as a bare "constructor
        # returned NULL" warning instead of a diagnosable refusal.
        if not GLib.VariantType.string_is_valid(_FLATPAK_SUPERBLOCK_TYPE):
            raise ValueError("invalid flatpak superblock type")
        delta = GLib.Variant.new_from_bytes(
            GLib.VariantType.new(_FLATPAK_SUPERBLOCK_TYPE),
            GLib.MappedFile.new(str(file), False).get_bytes(),
            False,
        )
        metadata = delta.get_child_value(0)
        magic = metadata.lookup_value("flatpak", GLib.VariantType.new("u"))
        ref = metadata.lookup_value("ref", GLib.VariantType.new("s"))
    except Exception as error:
        raise ArchitectureError(
            f"The flatpak bundle {file.name} is unreadable: {error}"
        ) from error
    if magic is None or magic.get_uint32() != _FLATPAK_BUNDLE_MAGIC:
        raise ArchitectureError(f"{file.name} is not a flatpak bundle")
    if ref is None:
        raise ArchitectureError(
            f"The flatpak bundle {file.name} carries no ref in its metadata"
        )
    value = ref.get_string()
    if len(value.split("/")) != 4 or not all(value.split("/")):
        raise ArchitectureError(
            f"The flatpak bundle {file.name} carries an unusable ref"
        )
    return value


def _deb_fields(file: Path) -> tuple[str, str]:
    """Read a deb's Package/Architecture fields without streaming its payload."""
    output = _run(
        ["dpkg-deb", "--field", str(file), "Package", "Architecture"]
    ).decode()
    fields: dict[str, str] = {}
    for line in output.splitlines():
        key, separator, value = line.partition(": ")
        if separator:
            fields[key] = value.strip()
    return fields.get("Package", ""), fields.get("Architecture", "")


def _resolve_deb_exempt(package: str, metadata: str, machine: str) -> bool:
    """Skip the oversized payload walk for x86-only Resolve debs on x86_64.

    These packages' multi-GiB payloads exceed archive bounds, so their trusted
    amd64 metadata stands in for payload evidence on an x86_64 host only.
    """
    return (
        machine == "x86_64"
        and metadata in {"amd64", "x86_64"}
        and package.strip().lower() in _RESOLVE_DEB_PACKAGES
    )


def validate_file(
    path: str | Path, *, machine: str | None = None, content_kind: str = "native"
) -> Payload:
    """Require consistent package/filename/ELF evidence before any mutation.

    Package metadata labels are canonicalized first: microarchitecture levels
    (CachyOS x86_64_v3 .PKGINFO, ALHP x86_64_v2 RPMs, APT amd64v3 variants) are
    native x86_64 evidence, not foreign ISAs.
    `data` and `source` are explicit declarations and cannot contain native code.
    `guest` is an explicit declaration that the package legitimately embeds
    foreign-platform binaries (VM guest assets, multi-platform prebuilds) as
    inert data: they are tolerated, while the package metadata label and any
    host-ISA ELF must still prove native compatibility.
    An all/noarch package is accepted only when its payload contains no native code.
    Known x86-only DaVinci Resolve debs skip payload walking because their size
    exceeds archive bounds, but still require amd64 metadata and an x86_64 host.
    """
    arch = host() if machine is None else normalize(machine)
    file = Path(path).resolve(strict=True)
    if not file.is_file():
        raise ArchitectureError("Payload missing or exceeds inspection limit")
    if content_kind not in {"native", "data", "source", "guest"}:
        raise ArchitectureError("Unknown content kind")
    payload = Payload(guest_isa=arch.value if content_kind == "guest" else None)
    metadata: str | None = None
    independent = content_kind in {"data", "source"}
    lower = file.name.lower()
    size = file.stat().st_size
    if not lower.endswith(".deb") and size > MAX_BYTES:
        raise ArchitectureError("Payload missing or exceeds inspection limit")
    if lower.endswith(".deb"):
        package, architecture = _deb_fields(file)
        metadata = canonical_package_architecture(architecture)
        resolve_exempt = _resolve_deb_exempt(package, metadata, arch.value)
        if size > MAX_BYTES and not resolve_exempt:
            raise ArchitectureError("Payload missing or exceeds inspection limit")
        if resolve_exempt:
            independent = False
        else:
            if metadata != "all":
                require_native([metadata], arch.value)
            with _payload_stream(["dpkg-deb", "--fsys-tarfile", str(file)]) as stream:
                _tar_stream(stream, payload, package_manager=True)
                stream.finish()
            independent = metadata == "all"
    elif lower.endswith(".rpm"):
        metadata = canonical_package_architecture(
            _run(["rpm", "-qp", "--qf", "%{ARCH}", str(file)]).decode().strip()
        )
        if metadata != "noarch":
            require_native([metadata], arch.value)
        with _payload_stream(["rpm2cpio", str(file)]) as stream:
            _cpio(stream, payload)
            stream.finish()
        independent = metadata == "noarch"
    elif lower.endswith(
        (
            ".tar",
            ".tar.gz",
            ".tar.xz",
            ".tgz",
            ".zip",
            ".whl",
            ".pkg.tar.zst",
            ".pkg.tar.xz",
            ".pacman",
        )
    ):
        # zstd Arch archives require an installed native decoder. bsdtar emits
        # an uncompressed tar, which is inspected with the same member policy.
        # pacman -U unpacks the payload itself, so declared link targets are
        # the package manager's own domain (same relaxation as deb/rpm).
        if lower.endswith((".pkg.tar.zst", ".pacman")):
            with _payload_stream(["bsdtar", "-cf", "-", "@" + str(file)]) as stream:
                _tar_stream(stream, payload, package_manager=True)
                stream.finish()
        else:
            with file.open("rb") as stream:
                _archive(stream, payload)
        if ".pkg.tar." in lower or lower.endswith(".pacman"):
            info = _run(["bsdtar", "-xOf", str(file), ".PKGINFO"]).decode()
            values = [
                line.split("=", 1)[1].strip()
                for line in info.splitlines()
                if line.startswith("arch =")
            ]
            if len(values) != 1:
                raise ArchitectureError("Missing/conflicting Arch package architecture")
            metadata = canonical_package_architecture(values[0])
            independent = metadata == "any"
    elif lower.endswith(".flatpakref"):
        # Reference files are inspected/resolved through Flatpak before install.
        raise ArchitectureError(
            "Flatpak references require remote architecture/availability preflight"
        )
    elif lower.endswith(".flatpak"):
        # The bundle's own ref metadata is the payload evidence: its arch
        # segment must normalize to a supported native ISA (foreign refs
        # refuse here) and is ISA-judged together with the filename hints
        # below, so a bundle whose ref contradicts its name is refused.
        metadata = normalize(flatpak_bundle_ref(file).split("/")[2]).value
    elif lower.endswith((".snap", ".eopkg")):
        raise ArchitectureError(
            f"Native payload inspection is not yet qualified for {file.suffix}; use a verified native repository route"
        )
    else:
        with file.open("rb") as stream:
            _member(file.name, size, stream, payload)
    hints = asset_architectures(file.name)
    if metadata and not independent:
        hints.append(metadata)
    if independent:
        if payload.architectures or hints or payload.foreign_binaries:
            raise ArchitectureError(
                "Architecture-independent metadata conflicts with native payload/name"
            )
    else:
        if not payload.architectures and not metadata:
            raise ArchitectureError(
                "Native payload architecture is unknown; missing metadata is not compatibility"
            )
        if content_kind == "guest" and not payload.architectures:
            raise ArchitectureError("Guest payload lacks host-ISA code evidence")
        require_native([*hints, *payload.architectures], arch.value)
    return payload


def validate_files(paths: Iterable[str], *, content_kind: str = "native") -> None:
    """Validate an entire batch before its first privileged/destructive action."""
    for path in paths:
        validate_file(path, content_kind=content_kind)


def validate_tree(path: str | Path, *, content_kind: str = "source") -> Payload:
    """Inspect a fetched source tree before installing build deps or invoking make."""
    root = Path(path).resolve(strict=True)
    payload = Payload()
    if not root.is_dir() or content_kind != "source":
        raise ArchitectureError("Expected an explicitly declared source directory")
    for file in root.rglob("*"):
        relative = file.relative_to(root)
        if ".git" in relative.parts:
            continue
        if file.is_symlink():
            if not file.resolve().is_relative_to(root):
                raise ArchitectureError(f"Source link escapes tree: {relative}")
        elif file.is_file():
            with file.open("rb") as stream:
                _member(str(relative), file.stat().st_size, stream, payload)
    if payload.architectures:
        raise ArchitectureError(
            "Explicit source tree contains precompiled native binaries"
        )
    return payload

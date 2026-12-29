# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""Hash a file and look for home directories, mount points and keys while it is read once."""

from __future__ import annotations

import hashlib
import re
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

from . import DatasetError

OVERLAP = 4096  # kept from one chunk to the next, so that a match across the border is found
# (literal, regular expression): the literal is a fast test, the expression says what was found
DEFAULT_PATTERNS: tuple[tuple[bytes, bytes], ...] = (
    (b"/home/", rb"/home/[A-Za-z0-9._-]+"),
    (b"/Users/", rb"/Users/[A-Za-z0-9._-]+"),
    (b"/mnt/", rb"/mnt/[A-Za-z0-9._-]+"),
    (b"/Volumes/", rb"/Volumes/[A-Za-z0-9._-]+"),
    (b"PRIVATE KEY", rb"-----BEGIN [A-Z ]*PRIVATE KEY"),
    (b"ghp_", rb"ghp_[A-Za-z0-9]{36}"),
    (b"github_pat_", rb"github_pat_[A-Za-z0-9_]{50,}"),
    (b"AKIA", rb"AKIA[0-9A-Z]{16}"),
)


class Scanner:
    """The patterns that must not appear in a published file.

    Args:
        extra: More regular expressions, from ``[scan] patterns``.
        allow: A match that one of these matches as a whole is let through.
    """

    def __init__(self, extra: tuple[str, ...] = (), allow: tuple[str, ...] = ()) -> None:
        self._tests = [(lit, re.compile(rx)) for lit, rx in DEFAULT_PATTERNS]
        self._tests += [(b"", re.compile(p.encode())) for p in extra]
        self._allow = [re.compile(p.encode()) for p in allow]

    def find(self, data: bytes, final: bool = True) -> set[str]:
        """Return the matches in ``data``; without ``final``, not those that may go on after its end."""
        found = set()
        for literal, rx in self._tests:
            if literal and literal not in data:
                continue
            for m in rx.finditer(data):
                if not m.group() or (m.end() == len(data) and not final):
                    continue
                if not any(a.fullmatch(m.group()) for a in self._allow):
                    found.add(m.group()[:120].decode("utf-8", "replace"))
        return found


class Inspector:
    """Takes a file chunk by chunk: size, sha256, and what the scanner finds.

    A gzip file is also inflated, so its content is scanned and a damaged one is noticed.
    """

    def __init__(self, scanner: Scanner, gzipped: bool = False) -> None:
        self.size = 0
        self.findings: set[str] = set()
        self._sha = hashlib.sha256()
        self._scanner = scanner
        self._gzipped = gzipped
        self._z = zlib.decompressobj(31) if gzipped else None
        self._carry = b""

    def update(self, chunk: bytes) -> None:
        self._sha.update(chunk)
        self.size += len(chunk)
        self._scan(self._inflate(chunk) if self._gzipped else chunk)

    def finish(self) -> None:
        if self._gzipped and self._z is not None and not self._z.eof:
            raise DatasetError("truncated gzip file")
        self.findings |= self._scanner.find(self._carry)

    def _scan(self, text: bytes) -> None:
        buf = self._carry + text if self._carry else text
        self.findings |= self._scanner.find(buf, final=False)
        self._carry = buf[-OVERLAP:]

    def _inflate(self, chunk: bytes) -> bytes:
        out = []
        try:
            while chunk:
                if self._z is None or self._z.eof:
                    # another member, or the zero padding that gzip allows at the end
                    if not chunk.strip(b"\0"):
                        break
                    self._z = zlib.decompressobj(31)
                out.append(self._z.decompress(chunk))
                chunk = self._z.unused_data
        except zlib.error as e:
            raise DatasetError(f"damaged gzip file: {e}") from e
        return b"".join(out)

    @property
    def sha256(self) -> str:
        return self._sha.hexdigest()


class InspectingReader:
    """A file object that shows the inspector every byte it hands out."""

    def __init__(self, fh: BinaryIO, inspector: Inspector) -> None:
        self._fh = fh
        self._inspector = inspector

    def read(self, size: int = -1) -> bytes:
        data = self._fh.read(size)
        self._inspector.update(data)
        return data


@contextmanager
def open_to_check(path: Path) -> Iterator[BinaryIO]:
    """Open a file for reading and ignore an error of the close.

    After a network share reconnected, closing a file that was open can fail although every byte was
    read. That error would hide the result of the ``with`` block, or the error that ended it. Use this
    where a digest of the bytes is compared: nothing is lost when a file that was only read fails to close.
    """
    fh = path.open("rb")
    try:
        yield fh
    finally:
        with suppress(OSError):
            fh.close()


class HashingReader:
    """Reads a file for an upload or a check, and hashes what was read (sha256 and md5)."""

    def __init__(self, fh: BinaryIO, size: int) -> None:
        self._fh = fh
        self._size = size
        self.done = 0
        self._sha = hashlib.sha256()
        self._md5 = hashlib.md5()

    def __len__(self) -> int:
        return self._size

    def __iter__(self):
        while chunk := self.read(1 << 20):
            yield chunk

    def read(self, size: int = -1) -> bytes:
        data = self._fh.read(size)
        self.done += len(data)
        self._sha.update(data)
        self._md5.update(data)
        return data

    @property
    def sha256(self) -> str:
        return self._sha.hexdigest()

    @property
    def md5(self) -> str:
        return self._md5.hexdigest()

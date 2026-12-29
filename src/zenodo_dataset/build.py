# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""Build the package of a dataset: one archive per ``[[archive]]``, the documents, PROVENANCE, SHA256SUMS.

The same files, configuration and revision give the same bytes: members are sorted, their time,
owner and mode are fixed. Every file is read once; nothing larger than ``LARGE`` is held in memory.
``SHA256SUMS`` is written last, so an interrupted build cannot be uploaded.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import lzma
import os
import platform
import re
import subprocess
import tarfile
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO

from . import DatasetError, __version__
from .config import PROVENANCE, README, SUMS, ArchiveSpec, DatasetConfig, load_metadata, matches
from .inspect import HashingReader, InspectingReader, Inspector, Scanner, open_to_check

LARGE = 16 * 2**20  # files above this are streamed instead of read ahead
CHUNK = 2**20
TAIL = 4096  # bytes read to find the last line of a log
RECORD_DIR = ".build"  # what --resume knows about finished archives; never uploaded
Log = Callable[[str], None]


# --- git ---------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True)


def git_revision(where: Path) -> tuple[str, bool]:
    """Return the commit of HEAD and whether tracked files have uncommitted changes."""
    head = _git(where, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise DatasetError(f"{where} is not in a git repository with a commit")
    dirty = bool(_git(where, "status", "--porcelain", "--untracked-files=no").stdout.strip())
    return head.stdout.decode().strip(), dirty


def check_sources(revision: str, paths: Sequence[Path]) -> list[str]:
    """Say which of ``paths`` differ from the version committed at ``revision`` (empty: none)."""
    problems = []
    for path in paths:
        path = path.resolve()
        top = _git(path.parent, "rev-parse", "--show-toplevel")
        if not path.is_file() or top.returncode != 0:
            problems.append(f"{path}: not a file in a git repository")
            continue
        root = Path(top.stdout.decode().strip()).resolve()
        rel = path.relative_to(root).as_posix()
        old = _git(root, "show", f"{revision}:{rel}")
        if old.returncode != 0:
            problems.append(f"{rel}: not committed at {revision[:12]}")
        elif old.stdout != path.read_bytes():
            problems.append(f"{rel}: differs from {revision[:12]}")
    return problems


# --- reading the inputs ------------------------------------------------------
def list_files(top: Path, spec: ArchiveSpec, jobs: int) -> list[str]:
    """List the files of ``top`` that ``spec`` selects, sorted by path.

    Raises:
        DatasetError: A symlink or special file would have to be followed, a pattern of
            ``require`` matches nothing, or nothing is selected.
    """
    def scan(rel: str) -> tuple[list[str], list[str]]:
        files, dirs = [], []
        with os.scandir(top / rel) as entries:
            for e in entries:
                path = f"{rel}/{e.name}" if rel else e.name
                if matches(path, spec.exclude):
                    continue
                if e.is_dir(follow_symlinks=False):
                    if not matches(path + "/", spec.exclude):  # "x/**" leaves out x as a whole
                        dirs.append(path)
                elif e.is_file(follow_symlinks=False):
                    files.append(path)
                else:
                    raise DatasetError(f"{spec.source}/{path}: neither a file nor a directory "
                                       "(a symlink?); exclude it or replace it by its target")
        return files, dirs

    if not top.is_dir():
        raise DatasetError(f"{spec.source}: no such directory below the root")
    found: list[str] = []
    level = [""]
    with ThreadPoolExecutor(jobs) as pool:
        while level:
            results = list(pool.map(scan, level))
            found += [f for files, _ in results for f in files if matches(f, spec.include)]
            level = [d for _, dirs in results for d in dirs]
    found.sort()
    if not found:
        raise DatasetError(f"{spec.source}: no file matches the include patterns")
    if SUMS in found:
        raise DatasetError(f"{spec.source}: has its own {SUMS}, which the build writes; exclude it")
    for pattern in (*spec.require, *(p for p, _ in spec.last_line)):
        if not any(matches(f, (pattern,)) for f in found):
            raise DatasetError(f"{spec.source}: nothing in the archive matches the required {pattern!r}")
    return found


def check_last_lines(top: Path, spec: ArchiveSpec, files: Sequence[str]) -> None:
    """Refuse a source whose logs do not end with the lines that ``last_line`` asks for."""
    for pattern, want in spec.last_line:
        for rel in files:
            if not matches(rel, (pattern,)):
                continue
            with (top / rel).open("rb") as fh:
                fh.seek(max(0, os.fstat(fh.fileno()).st_size - TAIL))
                lines = [ln.strip() for ln in fh.read().decode("utf-8", "replace").splitlines() if ln.strip()]
            last = lines[-1] if lines else ""
            if last != want:
                raise DatasetError(f"{spec.source}/{rel}: the last line is {last[:80]!r}, not {want!r}")


@dataclass
class _Loaded:
    path: str
    size: int
    data: bytes | None  # None: large, to be streamed
    inspector: Inspector


def _load(top: Path, rel: str, scanner: Scanner) -> _Loaded:
    inspector = Inspector(scanner, gzipped=rel.endswith((".gz", ".tgz")))
    with (top / rel).open("rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        if size > LARGE:
            return _Loaded(rel, size, None, inspector)
        data = fh.read()
    try:
        inspector.update(data)
        inspector.finish()
    except DatasetError as e:
        raise DatasetError(f"{rel}: {e}") from e
    return _Loaded(rel, len(data), data, inspector)


def _read_ahead(top: Path, files: Sequence[str], scanner: Scanner, jobs: int) -> Iterator[_Loaded]:
    """Yield the files in order while ``jobs`` threads read a bounded number of them ahead."""
    pool = ThreadPoolExecutor(jobs)
    try:
        rest = iter(files)
        queue = deque(pool.submit(_load, top, f, scanner) for f in islice(rest, 4 * jobs))
        while queue:
            loaded = queue.popleft().result()
            for f in islice(rest, 1):
                queue.append(pool.submit(_load, top, f, scanner))
            yield loaded
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


# --- writing -----------------------------------------------------------------
class _HashingWriter:
    """The archive file on its way to the disk."""

    def __init__(self, fh: BinaryIO) -> None:
        self._fh = fh
        self.size = 0
        self._sha = hashlib.sha256()

    def write(self, data: bytes) -> int:
        self._fh.write(data)
        self._sha.update(data)
        self.size += len(data)
        return len(data)

    def tell(self) -> int:
        return self.size

    def flush(self) -> None:
        self._fh.flush()

    @property
    def sha256(self) -> str:
        return self._sha.hexdigest()


@contextlib.contextmanager
def _compressor(out: _HashingWriter, compression: str, mtime: int) -> Iterator[Any]:
    if compression == "none":
        yield out
    elif compression == "gz":
        with gzip.GzipFile(filename="", mode="wb", compresslevel=9, fileobj=out, mtime=mtime) as z:
            yield z
    else:
        with lzma.LZMAFile(out, "wb", format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64,
                           preset=9 | lzma.PRESET_EXTREME) as z:
            yield z


def _tarinfo(name: str, mtime: int, size: int | None) -> tarfile.TarInfo:
    """A member with a fixed time, owner and mode; ``size`` None makes a directory."""
    info = tarfile.TarInfo(name)
    info.mtime = mtime
    if size is None:
        info.type, info.mode = tarfile.DIRTYPE, 0o755
    else:
        info.size, info.mode = size, 0o644
    return info


@dataclass
class ArchiveRecord:
    """What the package says about one archive."""

    name: str
    source: str
    files: int
    content_bytes: int
    size: int
    sha256: str


def _check_member(spec: ArchiveSpec, loaded: _Loaded) -> None:
    if loaded.inspector.findings:
        raise DatasetError(f"{spec.source}/{loaded.path}: must not be published: "
                           f"{sorted(loaded.inspector.findings)[:5]} "
                           "(exclude the file, or allow the match under [scan] allow)")


def build_archive(spec: ArchiveSpec, top: Path, files: Sequence[str], dest: Path, mtime: int,
                  scanner: Scanner, jobs: int) -> ArchiveRecord:
    """Write one archive. It holds ``<name>/`` with the files and their ``SHA256SUMS``."""
    sums: list[str] = []
    total = 0
    partial = dest.with_name(f".{dest.name}.partial")
    try:
        with partial.open("wb") as fh:
            out = _HashingWriter(fh)
            with _compressor(out, spec.compression, mtime) as stream, \
                    tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as tar:
                tar.addfile(_tarinfo(spec.name, mtime, None))
                seen: set[str] = set()
                for loaded in _read_ahead(top, files, scanner, jobs):
                    parts = loaded.path.split("/")[:-1]
                    for i in range(1, len(parts) + 1):
                        directory = "/".join(parts[:i])
                        if directory not in seen:
                            seen.add(directory)
                            tar.addfile(_tarinfo(f"{spec.name}/{directory}", mtime, None))
                    info = _tarinfo(f"{spec.name}/{loaded.path}", mtime, loaded.size)
                    if loaded.data is not None:
                        tar.addfile(info, io.BytesIO(loaded.data))
                    else:
                        with (top / loaded.path).open("rb") as src:
                            tar.addfile(info, InspectingReader(src, loaded.inspector))
                            if src.read(1):
                                raise DatasetError(f"{spec.source}/{loaded.path}: grew while it was read")
                        loaded.inspector.finish()
                    _check_member(spec, loaded)
                    sums.append(f"{loaded.inspector.sha256}  {loaded.path}\n")
                    total += loaded.size
                listing = "".join(sums).encode()
                tar.addfile(_tarinfo(f"{spec.name}/{SUMS}", mtime, len(listing)), io.BytesIO(listing))
            fh.flush()
            os.fsync(fh.fileno())
        if partial.stat().st_size != out.size:
            raise DatasetError(f"{dest.name}: {partial.stat().st_size} bytes on the disk, {out.size} written")
        os.replace(partial, dest)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return ArchiveRecord(dest.name, spec.source, len(files), total, out.size, out.sha256)


def _write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _fingerprint(cfg: DatasetConfig, spec: ArchiveSpec, files: Sequence[str]) -> str:
    key = json.dumps([__version__, asdict(spec), cfg.mtime, cfg.scan_patterns, cfg.scan_allow, list(files)],
                     sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()


def _reusable(record_path: Path, archive: Path, fingerprint: str) -> ArchiveRecord | None:
    try:
        saved = json.loads(record_path.read_text())
        record = ArchiveRecord(**saved["archive"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if saved.get("fingerprint") != fingerprint or not archive.is_file() or archive.stat().st_size != record.size:
        return None
    return record


def check_documents(cfg: DatasetConfig, scanner: Scanner) -> None:
    """The documents must be readable and free of what the scanner looks for."""
    load_metadata(cfg)
    extra = [path for _, path in cfg.extra]
    for path in cfg.documents:
        if not path.is_file():
            raise DatasetError(f"missing document: {path}")
        # dataset.toml holds the patterns themselves in [scan]; it is published only as an extra document
        if path == cfg.path and path not in extra:
            continue
        inspector = Inspector(scanner, gzipped=path.name.endswith((".gz", ".tgz")))
        try:
            inspector.update(path.read_bytes())
            inspector.finish()
        except DatasetError as e:
            raise DatasetError(f"{path.name}: {e}") from e
        if inspector.findings:
            raise DatasetError(f"{path.name}: must not be published: {sorted(inspector.findings)[:5]}")


def build(cfg: DatasetConfig, root: Path, out_dir: Path, *, only: Sequence[str] = (), resume: bool = False,
          allow_dirty: bool = False, jobs: int = 8, log: Log = print) -> list[ArchiveRecord]:
    """Build the package in ``out_dir``.

    Args:
        cfg: The configuration.
        root: Directory that holds the ``source`` directories.
        out_dir: Where the package goes; not inside a source.
        only: Names of archives; build these alone, for a rehearsal that cannot be published.
        resume: Keep archives that an earlier build finished with the same configuration and the
            same list of files. The contents of the inputs are not compared.
        allow_dirty: Accept uncommitted changes; the package can then only go to the sandbox.
        jobs: Threads that read files.
        log: Takes the progress messages.
    """
    unknown = sorted(set(only) - {a.name for a in cfg.archives})
    if unknown:
        raise DatasetError(f"no such archive: {unknown}")
    specs = [a for a in cfg.archives if not only or a.name in only]
    scanner = Scanner(cfg.scan_patterns, cfg.scan_allow)
    check_documents(cfg, scanner)
    revision, dirty = git_revision(cfg.path.parent)
    problems = check_sources(revision, cfg.documents)
    if (dirty or problems) and not allow_dirty:
        raise DatasetError("commit the changes first (or pass --allow-dirty for a rehearsal)"
                           + "".join(f"; {p}" for p in problems))
    tops = {}
    for spec in specs:
        top = (root / spec.source).resolve()
        if out_dir.resolve().is_relative_to(top):
            raise DatasetError(f"the output directory is inside the source {spec.source}")
        tops[spec.name] = top
    # Find what is missing or unfinished before hours of copying
    lists = {}
    for spec in specs:
        lists[spec.name] = list_files(tops[spec.name], spec, jobs)
        check_last_lines(tops[spec.name], spec, lists[spec.name])
    log(f"[build] {len(specs)} archives, {sum(map(len, lists.values())):,} files")

    (out_dir / RECORD_DIR).mkdir(parents=True, exist_ok=True)
    (out_dir / SUMS).unlink(missing_ok=True)
    records = []
    for i, spec in enumerate(specs, 1):
        files, dest = lists[spec.name], out_dir / spec.filename
        record_path = out_dir / RECORD_DIR / f"{spec.filename}.json"
        fingerprint = _fingerprint(cfg, spec, files)
        record = _reusable(record_path, dest, fingerprint) if resume else None
        if record:
            log(f"[build] {i}/{len(specs)} {dest.name}: kept from an earlier build")
        else:
            record_path.unlink(missing_ok=True)
            start = time.monotonic()
            record = build_archive(spec, tops[spec.name], files, dest, cfg.mtime, scanner, jobs)
            _write(record_path, json.dumps({"fingerprint": fingerprint, "archive": asdict(record)}).encode())
            log(f"[build] {i}/{len(specs)} {dest.name}: {record.files:,} files, {record.size / 1e6:,.1f} MB, "
                f"{time.monotonic() - start:.0f} s")
        records.append(record)

    extra = {name: path.read_bytes() for name, path in cfg.extra}
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in extra.items()}
    provenance = {
        "dataset": {"name": cfg.name, "version": cfg.version},
        **({"run_info": json.loads(cfg.run_info.read_text(encoding="utf-8"))} if cfg.run_info else {}),
        "archives": [asdict(r) for r in records],
        **({"documents": [{"name": n, "size": len(d), "sha256": digests[n]} for n, d in extra.items()]}
           if extra else {}),
        "packaging": {
            "tool": "zenodo-dataset-publisher", "tool_version": __version__,
            "repository": cfg.repository, "revision": revision, "uncommitted_changes": bool(dirty or problems),
            "partial": len(specs) != len(cfg.archives),
            "format": f"POSIX tar (pax), sorted by path, owner 0:0, mtime {cfg.mtime_utc}",
            "python": platform.python_version(),
        },
    }
    prov = (json.dumps(provenance, indent=2, ensure_ascii=False) + "\n").encode()
    if scanner.find(prov):
        raise DatasetError(f"{PROVENANCE}: must not be published: {sorted(scanner.find(prov))[:5]}")
    readme = cfg.readme.read_bytes()
    _write(out_dir / README, readme)
    for name, data in extra.items():
        _write(out_dir / name, data)
    _write(out_dir / PROVENANCE, prov)
    sums = {r.name: r.sha256 for r in records} | digests
    sums |= {README: hashlib.sha256(readme).hexdigest(), PROVENANCE: hashlib.sha256(prov).hexdigest()}
    _write(out_dir / SUMS, "".join(f"{h}  {n}\n" for n, h in sorted(sums.items())).encode())
    log(f"[build] {sum(r.size for r in records) / 1e9:.2f} GB in {out_dir}")
    return records


# --- checking a finished package ---------------------------------------------
def read_sums(text: str, where: str) -> dict[str, str]:
    """Parse a ``SHA256SUMS`` file into a mapping from name to digest."""
    listed: dict[str, str] = {}
    for line in text.splitlines():
        digest, sep, name = line.partition("  ")
        if not sep or not re.fullmatch(r"[0-9a-f]{64}", digest) or not name or name in listed:
            raise DatasetError(f"{where}: unexpected line {line!r}")
        listed[name] = digest
    return listed


def package_files(package: Path) -> dict[str, str]:
    """Return the files that ``SHA256SUMS`` lists, with their digests, after checking that they exist."""
    path = package / SUMS
    if not path.is_file():
        raise DatasetError(f"{path} is missing: the package was not built, or the build was interrupted")
    listed = read_sums(path.read_text(encoding="utf-8"), str(path))
    for name in listed:
        if "/" in name or name == SUMS or not (package / name).is_file():
            raise DatasetError(f"{path} lists {name}, which is not a file of the package")
    for name in (README, PROVENANCE):
        if name not in listed:
            raise DatasetError(f"{path} does not list {name}")
    return listed


def document_names(provenance: dict[str, Any]) -> set[str]:
    """The files of a package that are neither archives nor ``SHA256SUMS``."""
    return {README, PROVENANCE} | {d["name"] for d in provenance.get("documents", [])}


def _verify_archive(path: Path, want: str) -> int:
    """Check an archive and every member against the listing inside it, in one pass over the file."""
    members: dict[str, str] = {}
    listing = None
    top = ""
    with open_to_check(path) as fh:
        reader = HashingReader(fh, path.stat().st_size)
        try:
            with tarfile.open(fileobj=reader, mode="r|*") as tar:
                for info in tar:
                    top = top or info.name
                    if info.isdir():
                        continue
                    f = tar.extractfile(info) if info.isfile() else None
                    if f is None or not info.name.startswith(top + "/"):
                        raise DatasetError(f"{path.name}: unexpected member {info.name}")
                    rel = info.name[len(top) + 1:]
                    if rel == SUMS:
                        listing = read_sums(f.read().decode(), f"{path.name}: {SUMS}")
                        continue
                    h = hashlib.sha256()
                    while chunk := f.read(CHUNK):
                        h.update(chunk)
                    members[rel] = h.hexdigest()
        except (tarfile.TarError, EOFError, OSError, lzma.LZMAError) as e:
            raise DatasetError(f"{path.name}: cannot be read: {e}") from e
        while reader.read(CHUNK):
            pass
    if reader.sha256 != want:
        raise DatasetError(f"{path.name}: does not match {SUMS}")
    if listing != members:
        raise DatasetError(f"{path.name}: the members do not match the {SUMS} inside")
    return len(members)


def verify(package: Path, log: Log = print) -> None:
    """Read the whole package back and compare it with its checksums."""
    listed = package_files(package)
    prov = json.loads((package / PROVENANCE).read_text(encoding="utf-8"))
    archives = {a["name"] for a in prov["archives"]}
    if archives | document_names(prov) != set(listed):
        raise DatasetError(f"{PROVENANCE} and {SUMS} do not list the same files")
    for name, want in sorted(listed.items()):
        if name in archives:
            n = _verify_archive(package / name, want)
            log(f"[verify] {name}: OK ({n:,} files)")
        elif hashlib.sha256((package / name).read_bytes()).hexdigest() != want:
            raise DatasetError(f"{name}: does not match {SUMS}")
        else:
            log(f"[verify] {name}: OK")

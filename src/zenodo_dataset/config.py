# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""Read ``dataset.toml``: which files go into which archive, and the documents of the record."""

from __future__ import annotations

import datetime as dt
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import DatasetError

SUFFIX = {"none": ".tar", "gz": ".tar.gz", "xz": ".tar.xz"}
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# Never wanted, and written by macOS and Windows behind the user's back
ALWAYS_EXCLUDE = ("**/.DS_Store", "**/._*", "**/Thumbs.db")
# Written by the build next to the archives
README = "README.md"
PROVENANCE = "PROVENANCE.json"
SUMS = "SHA256SUMS"
# https://help.zenodo.org/docs/deposit/manage-files/ (read 2026-12-28)
MAX_FILES = 100
DEFAULT_QUOTA_GB = 50

_ARCHIVE_KEYS = {"include", "exclude", "require", "last_line", "compression"}


def glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a glob on a relative POSIX path. ``*`` stays within a directory, ``**`` does not."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i + 2)
            if end < 0:
                raise DatasetError(f"unclosed [ in the pattern {pattern!r}")
            body = pattern[i + 1:end].replace("\\", "\\\\")
            out.append("[^" + body[1:] + "]" if body[0] == "!" else "[" + body + "]")
            i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out), re.DOTALL)


def matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(glob_regex_cached(p).fullmatch(path) for p in patterns)


_cache: dict[str, re.Pattern[str]] = {}


def glob_regex_cached(pattern: str) -> re.Pattern[str]:
    if pattern not in _cache:
        _cache[pattern] = glob_regex(pattern)
    return _cache[pattern]


@dataclass(frozen=True)
class ArchiveSpec:
    """One archive of the record: a directory below the root, and what to take from it."""

    name: str
    source: str
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    require: tuple[str, ...]
    last_line: tuple[tuple[str, str], ...]
    compression: str

    @property
    def filename(self) -> str:
        return self.name + SUFFIX[self.compression]


@dataclass(frozen=True)
class DatasetConfig:
    """The contents of ``dataset.toml``; the paths of the documents are absolute."""

    path: Path
    name: str
    version: str
    mtime_utc: str
    repository: str
    quota_gb: float
    readme: Path
    metadata: Path
    description: Path
    run_info: Path | None
    extra: tuple[tuple[str, Path], ...]
    scan_patterns: tuple[str, ...]
    scan_allow: tuple[str, ...]
    archives: tuple[ArchiveSpec, ...]

    @property
    def mtime(self) -> int:
        return _epoch(self.mtime_utc)

    @property
    def documents(self) -> list[Path]:
        """Every tracked file that decides what the record says."""
        docs = [self.path, self.readme, self.metadata, self.description]
        return docs + ([self.run_info] if self.run_info else []) + [path for _, path in self.extra]


def _epoch(utc: str) -> int:
    try:
        t = dt.datetime.strptime(utc, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError) as e:
        raise DatasetError(f"dataset.mtime_utc must look like 2026-12-15T10:12:05Z, not {utc!r}") from e
    return int(t.replace(tzinfo=dt.UTC).timestamp())


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise DatasetError(f"{where} must be a list of strings")
    return tuple(value)


def _no_unknown(table: dict[str, Any], known: set[str], where: str) -> None:
    unknown = sorted(set(table) - known)
    if unknown:
        raise DatasetError(f"{where}: unknown keys {unknown}")


def _archive(entry: dict[str, Any], defaults: dict[str, Any], where: str) -> ArchiveSpec:
    _no_unknown(entry, _ARCHIVE_KEYS | {"name", "source"}, where)
    source = entry.get("source")
    if not isinstance(source, str) or not source or source.startswith("/") or ".." in source.split("/"):
        raise DatasetError(f"{where}: source must be a path below the root, not {source!r}")
    source = source.strip("/")
    name = entry.get("name", source.rsplit("/", 1)[-1])
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise DatasetError(f"{where}: {name!r} cannot be used as a file name")
    merged = {**defaults, **{k: v for k, v in entry.items() if k in _ARCHIVE_KEYS}}
    last_line = merged.get("last_line", {})
    if not isinstance(last_line, dict) or not all(isinstance(v, str) and v for v in last_line.values()):
        raise DatasetError(f"{where}: last_line must map patterns to strings")
    compression = merged.get("compression", "none")
    if compression not in SUFFIX:
        raise DatasetError(f"{where}: compression must be one of {sorted(SUFFIX)}, not {compression!r}")
    spec = ArchiveSpec(
        name=name, source=source,
        include=_strings(merged.get("include", ["**"]), f"{where}: include"),
        exclude=_strings(merged.get("exclude", []), f"{where}: exclude") + ALWAYS_EXCLUDE,
        require=_strings(merged.get("require", []), f"{where}: require"),
        last_line=tuple(sorted(last_line.items())), compression=compression)
    for pattern in (*spec.include, *spec.exclude, *spec.require, *last_line):
        glob_regex_cached(pattern)
    return spec


def _extra(value: Any, base: Path) -> tuple[tuple[str, Path], ...]:
    if not isinstance(value, dict) or not all(isinstance(v, str) and v for v in value.values()):
        raise DatasetError("[documents] extra must map file names to paths (put a name with a dot in quotes)")
    for name in value:
        if not NAME_RE.fullmatch(name):
            raise DatasetError(f"[documents] extra: {name!r} cannot be used as a file name")
    return tuple((name, base / path) for name, path in sorted(value.items()))


def load(path: Path) -> DatasetConfig:
    """Read and check ``dataset.toml``.

    Args:
        path: The file; the documents it names are relative to its directory.

    Raises:
        DatasetError: A key is missing, unknown or has a wrong value.
    """
    path = path.resolve()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise DatasetError(f"{path}: {e}") from e
    _no_unknown(raw, {"dataset", "documents", "scan", "defaults", "archive"}, path.name)
    ds, docs, scan = raw.get("dataset", {}), raw.get("documents", {}), raw.get("scan", {})
    _no_unknown(ds, {"name", "version", "mtime_utc", "repository", "quota_gb"}, "[dataset]")
    _no_unknown(docs, {"readme", "metadata", "description", "run_info", "extra"}, "[documents]")
    _no_unknown(scan, {"patterns", "allow"}, "[scan]")
    defaults = raw.get("defaults", {})
    _no_unknown(defaults, _ARCHIVE_KEYS, "[defaults]")
    for key in ("name", "version", "mtime_utc", "repository"):
        if not isinstance(ds.get(key), str) or not ds[key]:
            raise DatasetError(f"[dataset] needs {key}")
    entries = raw.get("archive", [])
    if not entries:
        raise DatasetError("no [[archive]] in the configuration")
    archives = tuple(_archive(e, defaults, f"[[archive]] {i + 1}") for i, e in enumerate(entries))
    base = path.parent
    extra = _extra(docs.get("extra", {}), base)
    names = [a.filename for a in archives] + [README, PROVENANCE, SUMS] + [name for name, _ in extra]
    double = sorted({n for n in names if names.count(n) > 1})
    if double:
        raise DatasetError(f"file names used more than once: {double}")
    if len(names) > MAX_FILES:
        raise DatasetError(f"{len(names)} files, and a Zenodo record holds at most {MAX_FILES}; join some archives")
    patterns = _strings(scan.get("patterns", []), "[scan] patterns")
    allow = _strings(scan.get("allow", []), "[scan] allow")
    for p in (*patterns, *allow):
        try:
            re.compile(p.encode())
        except re.error as e:
            raise DatasetError(f"[scan] {p!r} is not a regular expression: {e}") from e
    run_info = docs.get("run_info")
    cfg = DatasetConfig(
        path=path, name=ds["name"], version=ds["version"], mtime_utc=ds["mtime_utc"], repository=ds["repository"],
        quota_gb=float(ds.get("quota_gb", DEFAULT_QUOTA_GB)),
        readme=base / docs.get("readme", "README.md"), metadata=base / docs.get("metadata", "metadata.json"),
        description=base / docs.get("description", "description.html"),
        run_info=base / run_info if run_info else None, extra=extra,
        scan_patterns=patterns, scan_allow=allow, archives=archives)
    _epoch(cfg.mtime_utc)
    return cfg


def load_metadata(cfg: DatasetConfig) -> dict[str, Any]:
    """The metadata of the record: ``metadata.json`` with the description put in."""
    try:
        metadata = json.loads(cfg.metadata.read_text(encoding="utf-8"))
        description = cfg.description.read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as e:
        raise DatasetError(f"cannot read the metadata: {e}") from e
    if not isinstance(metadata, dict):
        raise DatasetError(f"{cfg.metadata}: not a JSON object")
    metadata["description"] = description
    for key in ("upload_type", "title", "creators", "license", "description"):
        if not metadata.get(key):
            raise DatasetError(f"the metadata has no {key}")
    if metadata.get("version") != cfg.version:
        raise DatasetError(f"{cfg.metadata.name} says version {metadata.get('version')!r}, "
                           f"{cfg.path.name} says {cfg.version!r}")
    return metadata

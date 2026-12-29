# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""A small dataset in a git repository, and an in-memory stand-in for the Zenodo API."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

TOML = """
[dataset]
name = "demo"
version = "1.0.0"
mtime_utc = "2026-12-15T10:12:05Z"
repository = "https://example.org/demo"

[documents]
run_info = "run-info.json"

[defaults]
include = ["system/**", "[0-9]*/T.gz", "log.*"]
exclude = ["**/uniform/**"]
require = ["system/controlDict"]
last_line = { "log.solver" = "End" }

[[archive]]
source = "case-a"

[[archive]]
source = "case-b"
name = "b"
compression = "xz"
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.org",
                           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                          check=True, capture_output=True, text=True).stdout


def write(path: Path, data: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def make_case(top: Path, seed: str) -> None:
    write(top / "system/controlDict", f"endTime 600; // {seed}\n")
    for t in ("0", "0.5", "10"):
        write(top / t / "T.gz", gzip.compress(f"{seed} {t} 283.15\n".encode() * 50, mtime=0))
        write(top / t / "phi.gz", gzip.compress(b"not selected", mtime=0))
        write(top / t / "uniform/T.gz", gzip.compress(b"excluded", mtime=0))
    write(top / "log.solver", "Time = 1\n\nEnd\n\n")
    write(top / ".DS_Store", "junk")


@pytest.fixture
def ds(tmp_path: Path) -> SimpleNamespace:
    root = tmp_path / "results"
    make_case(root / "case-a", "a")
    make_case(root / "case-b", "b")
    repo = tmp_path / "repo"
    docs = repo / "zenodo/demo"
    write(docs / "dataset.toml", TOML)
    write(docs / "README.md", "# demo\n")
    write(docs / "description.html", "<p>A demo.</p>\n")
    write(docs / "run-info.json", '{"cpu": "16 cores"}\n')
    write(docs / "metadata.json", json.dumps({
        "upload_type": "dataset", "title": "Demo", "creators": [{"name": "Doe, Jane"}],
        "license": "cc-by-4.0", "version": "1.0.0"}))
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "docs")
    return SimpleNamespace(root=root, repo=repo, docs=docs, config=docs / "dataset.toml", out=tmp_path / "out",
                           state=tmp_path / "out/.state/sandbox.json", tmp=tmp_path)


def add_extra(ds: SimpleNamespace, table: str = '"COPYING.txt" = "../../solver/COPYING"') -> None:
    """Give the dataset an extra document, which lives outside the directory of dataset.toml."""
    write(ds.repo / "solver/COPYING", "The text of a licence.\n")
    with ds.config.open("a") as f:
        f.write(f"\n[documents.extra]\n{table}\n")
    git(ds.repo, "add", ".")
    git(ds.repo, "commit", "-qm", "extra")


class FakeZenodo:
    """Behaves like ``requests.Session`` against the deposit API. ``fail`` holds errors to give first."""

    def __init__(self, base: str = "https://sandbox.zenodo.org/api") -> None:
        self.base = base
        self.headers: dict[str, str] = {}
        self.deps: dict[int, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail: list = []
        self.corrupt = False

    def request(self, method, url, allow_redirects=True, timeout=None, json=None, data=None, headers=None):
        assert allow_redirects is False and timeout
        assert self.headers["Authorization"] == "Bearer secret"
        self.calls.append((method, url.removeprefix(self.base)))
        body = b"".join(iter(lambda: data.read(7), b"")) if data is not None else None
        if self.fail:
            error = self.fail.pop(0)
            if isinstance(error, Exception):
                raise error
            return self._answer(error, {"message": "try later"})
        parts = url.removeprefix(self.base).strip("/").split("/")
        if parts[0] == "files":
            assert len(data) == len(body)
            dep = self.deps[int(parts[1])]
            stored = body + b"x" if self.corrupt else body
            dep["files"][parts[2]] = {"id": f"f-{parts[2]}", "filename": parts[2], "filesize": len(stored),
                                      "checksum": hashlib.md5(stored).hexdigest()}
            return self._answer(201, {"key": parts[2], "checksum": "md5:" + hashlib.md5(stored).hexdigest()})
        if len(parts) == 2:
            dep_id = 100 + len(self.deps)
            self.deps[dep_id] = {"id": dep_id, "submitted": False, "state": "unsubmitted", "files": {},
                                 "metadata": {"prereserve_doi": {"doi": f"10.5072/zenodo.{dep_id}"}},
                                 "links": {"bucket": f"{self.base}/files/{dep_id}", "html": f"https://x/{dep_id}"}}
            return self._answer(201, self.deps[dep_id])
        dep = self.deps.get(int(parts[2]))
        if dep is None:
            return self._answer(404, {})
        if parts[3:] == ["files"]:
            return self._answer(200, list(dep["files"].values()))
        if parts[3:4] == ["files"]:
            dep["files"] = {k: v for k, v in dep["files"].items() if v["id"] != parts[4]}
            return self._answer(204, None)
        if parts[3:] == ["actions", "publish"]:
            dep |= {"submitted": True, "doi": f"10.5072/zenodo.{dep['id']}"}
        elif method == "PUT":
            dep["metadata"] = {**json["metadata"], "prereserve_doi": dep["metadata"].get("prereserve_doi")}
        return self._answer(200, dep)

    @staticmethod
    def _answer(code, obj):
        content = b"" if obj is None else json.dumps(obj).encode()
        return SimpleNamespace(status_code=code, content=content, text=content.decode(),
                               json=lambda: json.loads(content))


@pytest.fixture
def server() -> FakeZenodo:
    return FakeZenodo()


@pytest.fixture
def stale(monkeypatch) -> SimpleNamespace:
    """Give files the handle that a network share leaves behind after it reconnected.

    Reading the files in ``names`` works, closing them fails; ``closed`` counts the failures.
    """
    result = SimpleNamespace(names=set(), closed=0)
    real_open = Path.open

    class StaleFile(io.BufferedReader):
        def close(self):
            if not self.closed:
                os.close(self.fileno())
                result.closed += 1
            super().close()  # EBADF from the system

    def open_(self, mode="r", *args, **kw):
        if self.name in result.names and mode == "rb":
            return StaleFile(io.FileIO(self))
        return real_open(self, mode, *args, **kw)

    monkeypatch.setattr(Path, "open", open_)
    return result

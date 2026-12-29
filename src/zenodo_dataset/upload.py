# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""Put a package on Zenodo: a draft first, publishing only after an explicit confirmation.

Uses the deposit API (``/api/deposit/depositions``) and its bucket for the files. The token is read
from a file and never printed. The state file remembers the id of the draft and, for every file that
was sent, its sha256 and md5: both come from the bytes that went out, so the md5 the server reports
is tied to the sha256 in ``SHA256SUMS`` without reading the archives again.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from . import DatasetError, __version__
from .build import CHUNK, Log, check_sources, document_names, package_files
from .config import MAX_FILES, PROVENANCE, README, SUMS, DatasetConfig, load_metadata
from .inspect import HashingReader, open_to_check

API_BASE = {"sandbox": "https://sandbox.zenodo.org/api", "production": "https://zenodo.org/api"}
TOKEN_FILE = {"sandbox": "~/.config/zenodo/sandbox-token", "production": "~/.config/zenodo/token"}
USER_AGENT = f"zenodo-dataset-publisher/{__version__}"
TIMEOUT_S = 120
UPLOAD_TIMEOUT_S = 3600
RETRY_WAIT_S = (10, 30, 90)
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# Keys that the server adds by itself. Any other key that only the server has was set in the web form
SERVER_ADDED_KEYS = frozenset({"doi", "imprint_publisher", "prereserve_doi", "publication_date"})


class ZenodoError(DatasetError):
    """The API answered with an error, or could not be reached."""

    def __init__(self, message: str, status: int | None = None, retry: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retry = retry


def read_token(path: Path) -> str:
    path = path.expanduser()
    if not path.is_file():
        raise ZenodoError(f"token file not found: {path}")
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise ZenodoError(f"token file {path} can be read by others (mode {mode:o}); chmod 600 it")
    token = path.read_text().strip()
    if not token:
        raise ZenodoError(f"token file is empty: {path}")
    return token


def _origin(url: str) -> tuple[str, str | None, int | None]:
    u = urlsplit(url)
    return u.scheme, u.hostname, u.port


def _md5(entry: dict[str, Any]) -> str:
    return str(entry.get("checksum", "")).removeprefix("md5:")


def _name(entry: dict[str, Any]) -> str:
    return str(entry.get("filename") or entry.get("key") or "")


def _size(entry: dict[str, Any]) -> int:
    return int(entry.get("filesize", entry.get("size", -1)))


class ZenodoClient:
    """A thin wrapper of the deposit API."""

    def __init__(self, base: str, token: str, session: Any = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if session is None:
            import requests
            session = requests.Session()
        self.base = base.rstrip("/")
        self._s = session
        self._sleep = sleep
        self._s.headers.update({"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT})

    def _once(self, method: str, url: str, **kw: Any) -> Any:
        # The bucket URL comes from an answer of the server: the token goes to no other origin,
        # and no redirect is followed
        if _origin(url) != _origin(self.base):
            raise ZenodoError(f"refusing to send the token to {url}: not on {self.base}")
        kw.setdefault("timeout", TIMEOUT_S)
        try:
            r = self._s.request(method, url, allow_redirects=False, **kw)
        except OSError as e:  # requests.RequestException is an OSError
            raise ZenodoError(f"{method} {url}: {type(e).__name__}: {e}", retry=True) from e
        if r.status_code not in (200, 201, 202, 204):
            raise ZenodoError(f"{method} {url} -> HTTP {r.status_code}: {(r.text or '')[:800]}",
                              status=r.status_code, retry=r.status_code in RETRY_STATUS)
        return None if r.status_code == 204 or not r.content else r.json()

    def _retry(self, what: Callable[[], Any], log: Log = print) -> Any:
        """Repeat a request that can be sent twice without harm."""
        for wait in RETRY_WAIT_S:
            try:
                return what()
            except ZenodoError as e:
                if not e.retry:
                    raise
                log(f"[zenodo] {e}; again in {wait} s")
                self._sleep(wait)
        return what()

    def create(self) -> dict[str, Any]:
        return self._once("POST", f"{self.base}/deposit/depositions", json={})

    def get(self, dep_id: int) -> dict[str, Any]:
        return self._retry(lambda: self._once("GET", f"{self.base}/deposit/depositions/{dep_id}"))

    def files(self, dep_id: int) -> list[dict[str, Any]]:
        return self._retry(lambda: self._once("GET", f"{self.base}/deposit/depositions/{dep_id}/files")) or []

    def delete_file(self, dep_id: int, file_id: str) -> None:
        self._once("DELETE", f"{self.base}/deposit/depositions/{dep_id}/files/{file_id}")

    def upload(self, bucket: str, path: Path, log: Log = print) -> tuple[dict[str, Any], HashingReader]:
        """Send a file; return the answer and the reader that hashed what was sent."""
        def put() -> tuple[dict[str, Any], HashingReader]:
            with open_to_check(path) as fh:
                body = HashingReader(fh, path.stat().st_size)
                answer = self._once("PUT", f"{bucket}/{quote(path.name)}", data=body, timeout=UPLOAD_TIMEOUT_S,
                                    headers={"Content-Type": "application/octet-stream"})
            return answer, body
        return self._retry(put, log)

    def set_metadata(self, dep_id: int, metadata: dict[str, Any]) -> None:
        self._retry(lambda: self._once("PUT", f"{self.base}/deposit/depositions/{dep_id}",
                                       json={"metadata": metadata}))

    def publish(self, dep_id: int) -> dict[str, Any]:
        return self._once("POST", f"{self.base}/deposit/depositions/{dep_id}/actions/publish")


# --- the state file ----------------------------------------------------------
def load_state(path: Path, env: str) -> dict[str, Any]:
    if not path.is_file():
        return {}
    state = json.loads(path.read_text())
    if state.get("env") != env:
        raise ZenodoError(f"{path} belongs to {state.get('env')}, not {env}")
    return state


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(tmp, path)


# --- checks ------------------------------------------------------------------
class Package:
    """A finished package and the documents of its record, checked before anything is sent."""

    def __init__(self, cfg: DatasetConfig, directory: Path, env: str) -> None:
        self.cfg, self.dir, self.env = cfg, directory, env
        self.metadata = load_metadata(cfg)
        self.sha256 = package_files(directory)
        for name in (README, PROVENANCE):
            self._check_digest(name)
        sums = (directory / SUMS).read_bytes()
        self.sums_sha256 = self.sha256[SUMS] = hashlib.sha256(sums).hexdigest()
        prov = json.loads((directory / PROVENANCE).read_text(encoding="utf-8"))
        self.packaging = prov["packaging"]
        self.sizes = {n: (directory / n).stat().st_size for n in self.sha256}
        recorded = {a["name"]: a for a in prov["archives"]}
        if set(recorded) | document_names(prov) | {SUMS} != set(self.sha256):
            raise DatasetError(f"{PROVENANCE} and {SUMS} do not list the same files")
        for name in sorted(document_names(prov) - {README, PROVENANCE}):
            self._check_digest(name)
        for name, a in recorded.items():
            if a["sha256"] != self.sha256[name] or a["size"] != self.sizes[name]:
                raise DatasetError(f"{name}: size or digest differs from {PROVENANCE}; build the package again")
        if prov["dataset"] != {"name": cfg.name, "version": cfg.version}:
            raise DatasetError(f"the package is {prov['dataset']}, not {cfg.name} {cfg.version}")
        self._check_revision()
        total = sum(self.sizes.values())
        if len(self.sizes) > MAX_FILES or total > cfg.quota_gb * 1e9:
            raise DatasetError(f"{len(self.sizes)} files with {total / 1e9:.1f} GB do not fit into a record of "
                               f"{MAX_FILES} files and {cfg.quota_gb:g} GB (add quota on the draft, "
                               "then set dataset.quota_gb)")

    def _check_digest(self, name: str) -> None:
        if hashlib.sha256((self.dir / name).read_bytes()).hexdigest() != self.sha256[name]:
            raise DatasetError(f"{name} does not match {SUMS}; build the package again")

    def _check_revision(self) -> None:
        rehearsal = [w for w, bad in (("uncommitted changes", self.packaging.get("uncommitted_changes") is not False),
                                      ("only some of the archives", self.packaging.get("partial") is not False)) if bad]
        if rehearsal and self.env != "sandbox":
            raise DatasetError(f"built with {' and '.join(rehearsal)}: only the sandbox takes this package")
        revision = str(self.packaging.get("revision"))
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise DatasetError(f"{PROVENANCE} has no packaging revision")
        if self.packaging.get("uncommitted_changes") is False:
            problems = check_sources(revision, self.cfg.documents)
            if problems:
                raise DatasetError("the documents do not belong to this package: " + "; ".join(problems)
                                   + "; build it again or check out that revision")

    def md5(self, name: str, state: dict[str, Any]) -> str:
        """The md5 of a file, from the state file if it was sent with the current content."""
        known = state.get("files", {}).get(name, {})
        if known.get("sha256") == self.sha256[name] and known.get("size") == self.sizes[name]:
            return known["md5"]
        with open_to_check(self.dir / name) as fh:
            reader = HashingReader(fh, self.sizes[name])
            while reader.read(CHUNK):
                pass
        if reader.sha256 != self.sha256[name]:
            raise DatasetError(f"{name} does not match {SUMS}; build the package again")
        state.setdefault("files", {})[name] = {"size": reader.done, "sha256": reader.sha256, "md5": reader.md5}
        return reader.md5


def compare_files(remote: Sequence[dict[str, Any]], package: Package, state: dict[str, Any]) -> list[str]:
    """Say how the files on the server differ from the package (empty: they do not)."""
    problems = []
    by_name = {_name(e): e for e in remote}
    for name in sorted(package.sha256):
        e = by_name.get(name)
        if e is None:
            problems.append(f"{name}: not on the server")
        elif _size(e) != package.sizes[name] or _md5(e) != package.md5(name, state):
            problems.append(f"{name}: size or md5 on the server differs from the package")
    problems += [f"{name}: on the server, not in the package" for name in sorted(set(by_name) - set(package.sha256))]
    return problems


def _normalise(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, dict) and set(value) == {"id"}:  # the server may write a licence as {"id": ...}
        return _normalise(value["id"])
    return value


def _contains(remote: Any, local: Any) -> bool:
    remote, local = _normalise(remote), _normalise(local)
    if isinstance(local, dict):
        return isinstance(remote, dict) and all(k in remote and _contains(remote[k], v) for k, v in local.items())
    if isinstance(local, list):
        return (isinstance(remote, list) and len(remote) == len(local)
                and all(_contains(r, x) for r, x in zip(remote, local, strict=True)))
    return remote == local


def compare_metadata(remote: dict[str, Any], local: dict[str, Any]) -> list[str]:
    """Say how the metadata on the server differ (empty: they do not)."""
    def show(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)[:200]
    problems = [f"metadata {k}: {show(remote.get(k))} on the server" for k, v in local.items()
                if not _contains(remote.get(k), v)]
    return problems + [f"metadata {k}: {show(remote[k])} on the server only"
                       for k in sorted(set(remote) - set(local) - SERVER_ADDED_KEYS)]


# --- the commands ------------------------------------------------------------
def draft(client: ZenodoClient, package: Package, state_path: Path, log: Log = print) -> dict[str, Any]:
    """Create or update the draft, and compare it with the package. Publishes nothing."""
    state = load_state(state_path, package.env)
    if state.get("id"):
        try:
            dep = client.get(state["id"])
        except ZenodoError as e:
            if e.status in (404, 410):
                raise ZenodoError(f"draft {state['id']} is gone from {package.env}; delete {state_path} "
                                  "to create another one") from e
            raise
        if dep.get("submitted"):
            raise ZenodoError(f"deposition {state['id']} is already published; a change needs a new version, "
                              "which this tool does not make")
        log(f"[zenodo] using draft {dep['id']}")
    else:
        dep = client.create()
        state = {"env": package.env, "id": dep["id"], "files": {}}
        log(f"[zenodo] created draft {dep['id']}")
        try:
            save_state(state_path, state)
        except OSError as e:
            raise ZenodoError(f"created draft {dep['id']} but could not write {state_path}: {e}. Write "
                              f"{json.dumps(state)} there, or the next run creates another draft") from e
    dep_id, bucket = dep["id"], dep["links"]["bucket"]

    keep = set()
    for entry in client.files(dep_id):
        name = _name(entry)
        if name in package.sha256 and _md5(entry) == package.md5(name, state):
            keep.add(name)
            log(f"[zenodo] {name}: already there")
        else:
            client.delete_file(dep_id, entry["id"])
            log(f"[zenodo] {name}: removed from the draft")
    # Small files first: a problem with the token or the quota shows before the long uploads
    for name in sorted(set(package.sha256) - keep, key=lambda n: (package.sizes[n], n)):
        start = time.monotonic()
        answer, sent = client.upload(bucket, package.dir / name, log)
        if sent.sha256 != package.sha256[name]:
            raise ZenodoError(f"{name}: the bytes sent do not match {SUMS}; build the package again")
        if _md5(answer) != sent.md5:
            raise ZenodoError(f"{name}: md5 {_md5(answer)} on the server, {sent.md5} sent; run draft again")
        state.setdefault("files", {})[name] = {"size": sent.done, "sha256": sent.sha256, "md5": sent.md5}
        save_state(state_path, state)
        log(f"[zenodo] {name}: sent {sent.done / 1e6:,.1f} MB in {time.monotonic() - start:.0f} s")

    client.set_metadata(dep_id, package.metadata)
    dep = client.get(dep_id)
    problems = compare_files(client.files(dep_id), package, state)
    problems += compare_metadata(dep.get("metadata", {}), package.metadata)
    if problems:
        raise ZenodoError("the draft does not match the package: " + "; ".join(problems))
    links = dep.get("links", {})
    state |= {"html": links.get("html") or links.get("latest_draft_html"), "sums_sha256": package.sums_sha256,
              "doi": dep.get("doi") or dep.get("metadata", {}).get("prereserve_doi", {}).get("doi")}
    save_state(state_path, state)
    log(f"[zenodo] draft {dep_id} matches the package; review it: {state['html']}")
    log(f"[zenodo] sha256 of {SUMS}: {package.sums_sha256}")
    return state


def status(client: ZenodoClient, package: Package, state_path: Path, log: Log = print) -> list[str]:
    """Compare the draft with the package and return the differences."""
    state = load_state(state_path, package.env)
    if not state.get("id"):
        raise ZenodoError(f"no draft recorded in {state_path}")
    dep = client.get(state["id"])
    problems = compare_files(client.files(state["id"]), package, state)
    problems += compare_metadata(dep.get("metadata", {}), package.metadata)
    log(f"[zenodo] {package.env} deposition {dep['id']}: state={dep.get('state')} submitted={dep.get('submitted')}")
    log(f"[zenodo] {dep.get('metadata', {}).get('title')}")
    log(f"[zenodo] sha256 of {SUMS}: {package.sums_sha256}, packaged at {package.packaging['revision']}")
    for p in problems or ["files and metadata match the package"]:
        log(f"[zenodo] {p}")
    return problems


def publish(client: ZenodoClient, package: Package, state_path: Path, confirm: int | None,
            sums_sha256: str | None, log: Log = print) -> dict[str, Any]:
    """Publish the draft. This registers a DOI and cannot be undone.

    Args:
        client: The API.
        package: The package that was reviewed.
        state_path: The state file.
        confirm: The id of the draft.
        sums_sha256: The sha256 of the ``SHA256SUMS`` that was reviewed; it stands for every file.
        log: Takes the progress messages.
    """
    state = load_state(state_path, package.env)
    if not state.get("id"):
        raise ZenodoError(f"no draft recorded in {state_path}")
    if confirm != state["id"]:
        raise ZenodoError(f"refusing to publish: pass --confirm {state['id']}")
    if sums_sha256 != package.sums_sha256:
        raise ZenodoError(f"refusing to publish: {SUMS} here has sha256 {package.sums_sha256}, "
                          f"not the reviewed {sums_sha256}")
    if package.packaging.get("uncommitted_changes") is not False or package.packaging.get("partial") is not False:
        raise ZenodoError("refusing to publish a rehearsal (--allow-dirty or --only)")
    dep = client.get(state["id"])
    if dep.get("submitted"):
        raise ZenodoError(f"deposition {state['id']} is already published")
    problems = compare_files(client.files(state["id"]), package, state)
    problems += compare_metadata(dep.get("metadata", {}), package.metadata)
    if problems:
        raise ZenodoError("refusing to publish, the draft differs from the package: " + "; ".join(problems))
    dep = client.publish(state["id"])
    links = dep.get("links", {})
    state |= {"published": True, "doi": dep.get("doi"), "html": links.get("record_html") or links.get("html")}
    log(f"[zenodo] published {state['id']}: doi {state['doi']} {state['html']}")
    try:
        save_state(state_path, state)
    except OSError as e:
        raise ZenodoError(f"published (doi {state['doi']}), but could not write {state_path}: {e}") from e
    return state

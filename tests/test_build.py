# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""What ends up in a package, that it is reproducible, and what stops a build."""

import gzip
import hashlib
import json
import tarfile
from pathlib import Path

import pytest
from conftest import add_extra, git, make_case, write

from zenodo_dataset import DatasetError
from zenodo_dataset import build as bd
from zenodo_dataset import config as cf
from zenodo_dataset.inspect import open_to_check


def run(ds, out=None, **kw):
    log = []
    records = bd.build(cf.load(ds.config), ds.root, out or ds.out, log=log.append, **kw)
    return records, log


def edit(path, old, new):
    text = path.read_text()
    assert text.count(old) == 1
    path.write_text(text.replace(old, new))


CONTENT = ["", "/0", "/0.5", "/0.5/T.gz", "/0/T.gz", "/10", "/10/T.gz", "/SHA256SUMS", "/log.solver", "/system",
           "/system/controlDict"]


@pytest.mark.parametrize("name, top", [("case-a.tar", "case-a"), ("b.tar.xz", "b")])
def test_archive_holds_exactly_the_selected_files(ds, name, top):
    run(ds)
    with tarfile.open(ds.out / name) as tar:
        assert sorted(tar.getnames()) == sorted(top + c for c in CONTENT)
        assert {(m.mtime, m.uid, m.gid, m.uname, m.gname) for m in tar} == {(1797329525, 0, 0, "", "")}
        assert {m.mode for m in tar if m.isfile()} == {0o644}
        names = tar.getnames()
        files = [m.name for m in tar if m.isfile()]
        assert files == [*sorted(files[:-1]), f"{top}/SHA256SUMS"]
        assert names.index(f"{top}/10") < names.index(f"{top}/10/T.gz")
        source = ds.root / ("case-a" if top == "case-a" else "case-b")
        assert tar.extractfile(f"{top}/10/T.gz").read() == (source / "10/T.gz").read_bytes()


def test_rebuilt_package_is_byte_identical(ds):
    run(ds, jobs=1)
    run(ds, out=ds.tmp / "again", jobs=7)
    names = sorted(p.name for p in ds.out.iterdir() if p.is_file())
    assert names == ["PROVENANCE.json", "README.md", "SHA256SUMS", "b.tar.xz", "case-a.tar"]
    for name in names:
        assert (ds.out / name).read_bytes() == (ds.tmp / "again" / name).read_bytes()


def test_large_files_are_streamed_to_the_same_archive(ds, monkeypatch):
    run(ds)
    monkeypatch.setattr(bd, "LARGE", 10)
    run(ds, out=ds.tmp / "again")
    assert (ds.out / "case-a.tar").read_bytes() == (ds.tmp / "again/case-a.tar").read_bytes()


def test_provenance_names_the_revision_and_the_archives(ds):
    records, _ = run(ds)
    prov = json.loads((ds.out / "PROVENANCE.json").read_text())
    assert prov["packaging"]["revision"] == git(ds.repo, "rev-parse", "HEAD").strip()
    assert (prov["packaging"]["partial"], prov["packaging"]["uncommitted_changes"]) == (False, False)
    assert prov["run_info"] == {"cpu": "16 cores"}
    assert [(a["name"], a["files"], a["sha256"]) for a in prov["archives"]] == [
        ("case-a.tar", 5, records[0].sha256), ("b.tar.xz", 5, records[1].sha256)]


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("rel, data", [
    ("log.extra", b"Case : /home/alice/run\n"),
    ("log.extra", b"mounted at /mnt/nas\n"),
    ("log.extra", b"x" * 50 + b"/Users/bob"),
    ("10/T.gz", gzip.compress(b"0\n" * 9000 + b"/home/alice\n")),
    ("10/T.gz", gzip.compress(b"clean\n") + gzip.compress(b"/home/alice\n")),
])
def test_private_paths_stop_the_build(ds, monkeypatch, large, rel, data):
    if large:
        monkeypatch.setattr(bd, "LARGE", 1)
    write(ds.root / "case-a" / rel, data)
    with pytest.raises(DatasetError, match="must not be published.*(/home/alice|/mnt/nas|/Users/bob)"):
        run(ds)
    assert not list(ds.out.glob("*.tar")) and not list(ds.out.glob(".*.partial"))
    assert not (ds.out / "SHA256SUMS").exists()


def test_a_failed_build_cannot_be_uploaded(ds):
    run(ds)
    write(ds.root / "case-b/10/T.gz", "damaged")
    with pytest.raises(DatasetError):
        run(ds)
    with pytest.raises(DatasetError, match="was not built, or the build was interrupted"):
        bd.package_files(ds.out)


def test_private_path_in_the_provenance_stops_the_build(ds):
    edit(ds.config, "https://example.org/demo", "/Users/alice/demo")
    git(ds.repo, "commit", "-qam", "repository")
    with pytest.raises(DatasetError, match="PROVENANCE.json: must not be published"):
        run(ds)


def test_growing_file_is_noticed(ds, monkeypatch):
    monkeypatch.setattr(bd, "LARGE", 1)
    real = bd._load

    def early(top, rel, scanner):
        loaded = real(top, rel, scanner)
        loaded.size -= rel == "log.solver"
        return loaded
    monkeypatch.setattr(bd, "_load", early)
    with pytest.raises(DatasetError, match="log.solver: grew"):
        run(ds)


def test_scan_finds_a_match_across_chunks():
    from zenodo_dataset.inspect import Inspector, Scanner
    text = b"a" * 5000 + b" /home/openfoam/x /home/alice/y"
    for cut in range(5000, len(text)):
        inspector = Inspector(Scanner(allow=("/home/openfoam",)))
        inspector.update(text[:cut])
        inspector.update(text[cut:])
        inspector.finish()
        assert inspector.findings == {"/home/alice"}, cut


def test_allowed_and_extra_patterns(ds):
    write(ds.root / "case-a/log.extra", "/home/openfoam/run on host-01\n")
    with ds.config.open("a") as f:
        f.write('\n[scan]\nallow = ["/home/openfoam"]\n')
    git(ds.repo, "commit", "-qam", "allow")
    run(ds)
    edit(ds.config, 'allow = ["/home/openfoam"]', 'allow = ["/home/openfoam"]\npatterns = ["host-[0-9]+"]')
    git(ds.repo, "commit", "-qam", "pattern")
    with pytest.raises(DatasetError, match="host-01"):
        run(ds)


def test_private_path_in_a_document_stops_the_build(ds):
    write(ds.docs / "README.md", "see /Users/alice/data\n")
    git(ds.repo, "commit", "-qam", "readme")
    with pytest.raises(DatasetError, match="README.md: must not be published"):
        run(ds)


@pytest.mark.parametrize("data, message", [
    (gzip.compress(b"field" * 100)[:-9], "truncated"), (b"not gzip at all", "damaged")])
def test_broken_gzip_stops_the_build(ds, data, message):
    write(ds.root / "case-a/10/T.gz", data)
    with pytest.raises(DatasetError, match=message):
        run(ds)


def test_unfinished_run_stops_the_build(ds):
    write(ds.root / "case-b/log.solver", "Time = 1\nEnd\nTime = 2\n")
    with pytest.raises(DatasetError, match="case-b/log.solver: the last line is 'Time = 2'"):
        run(ds)
    assert not ds.out.exists()  # noticed before case-a was copied


def test_missing_required_file_is_noticed_before_anything_is_written(ds):
    (ds.root / "case-b/system/controlDict").unlink()
    with pytest.raises(DatasetError, match="case-b: nothing in the archive matches.*controlDict"):
        run(ds)
    assert not ds.out.exists()


def test_symlink_inside_a_source_is_refused_but_the_source_may_be_one(ds):
    (ds.root / "case-a").rename(ds.tmp / "elsewhere")
    (ds.root / "case-a").symlink_to(ds.tmp / "elsewhere")
    run(ds)
    (ds.tmp / "elsewhere/20").symlink_to(ds.tmp / "elsewhere/10")
    with pytest.raises(DatasetError, match="symlink"):
        run(ds)


def test_uncommitted_or_untracked_documents_are_refused(ds):
    write(ds.docs / "README.md", "# changed\n")
    with pytest.raises(DatasetError, match="commit the changes first"):
        run(ds)
    run(ds, allow_dirty=True)
    assert json.loads((ds.out / "PROVENANCE.json").read_text())["packaging"]["uncommitted_changes"] is True
    git(ds.repo, "checkout", "-q", ".")
    git(ds.repo, "rm", "-q", "--cached", "zenodo/demo/run-info.json")
    git(ds.repo, "commit", "-qm", "untrack")
    with pytest.raises(DatasetError, match="run-info.json: not committed"):
        run(ds)


def test_resume_keeps_finished_archives_only_when_nothing_changed(ds):
    run(ds)
    _, log = run(ds, resume=True)
    assert sum("kept" in line for line in log) == 2
    write(ds.root / "case-a/20/T.gz", gzip.compress(b"new"))
    (ds.out / "b.tar.xz").write_bytes(b"short")
    _, log = run(ds, resume=True)
    assert sum("kept" in line for line in log) == 0
    _, log = run(ds)
    assert sum("kept" in line for line in log) == 0
    bd.verify(ds.out, lambda _: None)


def test_resume_rebuilds_an_archive_with_another_source(ds):
    run(ds)
    edit(ds.config, 'source = "case-b"', 'source = "case-c"')
    git(ds.repo, "commit", "-qam", "source")
    make_case(ds.root / "case-c", "c")  # the same names as in case-b
    records, _ = run(ds, resume=True)
    assert records[1].source == "case-c"
    with tarfile.open(ds.out / "b.tar.xz") as tar:
        assert b"// c" in tar.extractfile("b/system/controlDict").read()


def test_only_marks_the_package_as_partial(ds):
    run(ds, only=["b"])
    assert json.loads((ds.out / "PROVENANCE.json").read_text())["packaging"]["partial"] is True
    assert not (ds.out / "case-a.tar").exists()
    with pytest.raises(DatasetError, match="no such archive"):
        run(ds, only=["c"])


def test_output_inside_a_source_is_refused(ds):
    with pytest.raises(DatasetError, match="inside the source"):
        run(ds, out=ds.root / "case-a/out")


@pytest.mark.parametrize("name", ["case-a.tar", "b.tar.xz", "README.md", "PROVENANCE.json"])
def test_verify_notices_one_changed_byte(ds, name):
    run(ds)
    bd.verify(ds.out, lambda _: None)
    data = bytearray((ds.out / name).read_bytes())
    data[len(data) // 2] ^= 1
    (ds.out / name).write_bytes(data)
    with pytest.raises((DatasetError, ValueError)):
        bd.verify(ds.out, lambda _: None)


def test_verify_accepts_a_failing_close_but_not_a_changed_byte(ds, stale):
    run(ds)
    path = ds.out / "case-a.tar"
    data = bytearray(path.read_bytes())
    stale.names = {"case-a.tar"}
    bd.verify(ds.out, lambda _: None)
    assert stale.closed == 1
    data[-1] ^= 1
    path.write_bytes(data)
    with pytest.raises(DatasetError, match="case-a.tar"):
        bd.verify(ds.out, lambda _: None)


def test_read_errors_are_not_ignored_with_the_close(tmp_path, stale):
    write(tmp_path / "a.tar", "data")
    stale.names = {"a.tar"}
    with pytest.raises(OSError, match="while reading"), open_to_check(tmp_path / "a.tar"):
        raise OSError("while reading")
    assert stale.closed == 1


def test_verify_checks_the_archive_and_its_members_separately(ds):
    run(ds)
    path, sums = ds.out / "case-a.tar", ds.out / "SHA256SUMS"
    good = path.read_bytes()
    path.write_bytes(good[:-1] + b"x")  # the padding: no member changes
    with pytest.raises(DatasetError, match="case-a.tar: does not match SHA256SUMS"):
        bd.verify(ds.out, lambda _: None)
    bad = good.replace(b"endTime 600", b"endTime 900")
    path.write_bytes(bad)
    sums.write_text(sums.read_text().replace(hashlib.sha256(good).hexdigest(), hashlib.sha256(bad).hexdigest()))
    with pytest.raises(DatasetError, match="members do not match"):
        bd.verify(ds.out, lambda _: None)


@pytest.mark.parametrize("pattern, path, want", [
    ("[0-9]*/T.gz", "0.5/T.gz", True), ("[0-9]*/T.gz", "0.5/uniform/T.gz", False), ("[!0-9]*", "10", False),
    ("**/T", "T", True), ("**/T", "a/b/T", True), ("a/**", "a/b/c", True), ("log.*", "xlog.a", False),
    ("?.gz", "T.gz", True), ("a+b", "aab", False)])
def test_glob(pattern, path, want):
    assert bool(cf.glob_regex(pattern).fullmatch(path)) is want


@pytest.mark.parametrize("old, new, message", [
    ('version = "1.0.0"', 'version = "1.0.1"', "says version"),
    ('source = "case-a"', 'source = "../case-a"', "below the root"),
    ('source = "case-a"', 'source = "case-a"\nincldue = ["x"]', "unknown keys"),
    ('compression = "xz"', 'compression = "zip"', "compression"),
    ('name = "b"\ncompression = "xz"', 'name = "case-a"', "more than once"),
    ("2026-12-15T10:12:05Z", "2026-12-15", "mtime_utc"),
])
def test_wrong_configuration_is_refused(ds, old, new, message):
    edit(ds.config, old, new)
    with pytest.raises(DatasetError, match=message):
        run(ds, allow_dirty=True)


def test_extra_document_is_part_of_the_package(ds):
    add_extra(ds)
    run(ds)
    run(ds, out=ds.tmp / "again")
    data = (ds.repo / "solver/COPYING").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    assert (ds.out / "COPYING.txt").read_bytes() == data
    assert f"{digest}  COPYING.txt\n" in (ds.out / "SHA256SUMS").read_text()
    assert json.loads((ds.out / "PROVENANCE.json").read_text())["documents"] == [
        {"name": "COPYING.txt", "size": len(data), "sha256": digest}]
    assert (ds.out / "SHA256SUMS").read_bytes() == (ds.tmp / "again/SHA256SUMS").read_bytes()
    log = []
    bd.verify(ds.out, log.append)
    assert "[verify] COPYING.txt: OK" in log
    (ds.out / "COPYING.txt").write_bytes(data[:-1] + b"x")
    with pytest.raises(DatasetError, match="COPYING.txt: does not match"):
        bd.verify(ds.out, lambda _: None)


def test_a_package_without_extra_documents_does_not_mention_them(ds):
    run(ds)
    assert "documents" not in json.loads((ds.out / "PROVENANCE.json").read_text())


def test_verify_notices_a_document_that_the_provenance_does_not_list(ds):
    run(ds)
    write(ds.out / "stray.txt", "x")
    with (ds.out / "SHA256SUMS").open("a") as f:
        f.write(f"{hashlib.sha256(b'x').hexdigest()}  stray.txt\n")
    with pytest.raises(DatasetError, match="do not list the same files"):
        bd.verify(ds.out, lambda _: None)


@pytest.mark.parametrize("name, data", [
    ("COPYING", b"see /Users/alice/x\n"), ("notes.gz", gzip.compress(b"see /Users/alice/x\n"))])
def test_private_path_in_an_extra_document_stops_the_build(ds, name, data):
    write(ds.repo / "solver" / name, data)
    add_extra(ds, f'"x" = "../../solver/{name}"')
    if name == "COPYING":  # add_extra wrote its own text there
        write(ds.repo / "solver/COPYING", data)
        git(ds.repo, "commit", "-qam", "private")
    with pytest.raises(DatasetError, match=f"{name}: must not be published.*/Users/alice"):
        run(ds)


def test_the_configuration_is_scanned_when_it_is_published(ds):
    with ds.config.open("a") as f:
        f.write('\n[scan]\npatterns = ["host-01"]\n')
    git(ds.repo, "commit", "-qam", "pattern")
    run(ds)
    add_extra(ds, '"dataset.toml" = "dataset.toml"')
    with pytest.raises(DatasetError, match="dataset.toml: must not be published.*host-01"):
        run(ds)


def test_extra_document_must_exist_and_be_committed(ds):
    add_extra(ds)
    write(ds.repo / "solver/COPYING", "Changed.\n")
    with pytest.raises(DatasetError, match="solver/COPYING: differs"):
        run(ds)
    (ds.repo / "solver/COPYING").unlink()
    with pytest.raises(DatasetError, match="missing document: .*COPYING"):
        run(ds)


@pytest.mark.parametrize("table, message", [
    ('COPYING.txt = "../../solver/COPYING"', "in quotes"),
    ('"a/COPYING" = "../../solver/COPYING"', "cannot be used as a file name"),
    ('".state" = "../../solver/COPYING"', "cannot be used as a file name"),
    ('"README.md" = "../../solver/COPYING"', "more than once"),
    ('"case-a.tar" = "../../solver/COPYING"', "more than once"),
])
def test_wrong_extra_documents_are_refused(ds, table, message):
    add_extra(ds, table)
    with pytest.raises(DatasetError, match=message):
        cf.load(ds.config)


def test_extra_documents_count_as_files_of_the_record(ds):
    add_extra(ds, "\n".join(f'"f{i}" = "../../solver/COPYING"' for i in range(95)))
    assert len(cf.load(ds.config).extra) == 95  # with 2 archives, README, PROVENANCE and SHA256SUMS: 100
    with ds.config.open("a") as f:
        f.write('"f95" = "../../solver/COPYING"\n')
    with pytest.raises(DatasetError, match="101 files"):
        cf.load(ds.config)


def test_the_example_is_a_valid_configuration():
    cfg = cf.load(Path(__file__).parents[1] / "examples/dataset/dataset.toml")
    assert [a.filename for a in cfg.archives] == ["case-coarse.tar", "case-fine.tar"]
    assert cf.load_metadata(cfg)["version"] == "1.0.0"
    assert all(d.is_file() for d in cfg.documents)

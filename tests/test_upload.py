# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""Drafts, comparisons and the conditions for publishing, against a fake API."""

import hashlib
import json

import pytest
from conftest import FakeZenodo, add_extra, git, write

from zenodo_dataset import DatasetError, cli
from zenodo_dataset import build as bd
from zenodo_dataset import config as cf
from zenodo_dataset import upload as up


def quiet(_):
    pass


@pytest.fixture
def built(ds):
    bd.build(cf.load(ds.config), ds.root, ds.out, log=quiet)
    return ds


def client(server, waits=None):
    return up.ZenodoClient(server.base, "secret", session=server, sleep=(waits if waits is not None else []).append)


def package(ds, env="sandbox"):
    return up.Package(cf.load(ds.config), ds.out, env)


def make_draft(ds, server):
    return up.draft(client(server), package(ds), ds.state, quiet)


def puts(server):
    return [u.rsplit("/", 1)[-1] for m, u in server.calls if m == "PUT" and u.startswith("/files/")]


def test_draft_sends_every_file_once_and_publishes_nothing(built, server):
    state = make_draft(built, server)
    assert sorted(puts(server)) == ["PROVENANCE.json", "README.md", "SHA256SUMS", "b.tar.xz", "case-a.tar"]
    dep = server.deps[state["id"]]
    for name, entry in dep["files"].items():
        assert entry["checksum"] == hashlib.md5((built.out / name).read_bytes()).hexdigest()
    assert dep["metadata"]["description"] == "<p>A demo.</p>"
    assert not dep["submitted"]
    server.calls.clear()
    make_draft(built, server)
    assert puts(server) == [] and len(server.deps) == 1


def test_extra_document_is_sent_and_removed_with_the_configuration(ds, server):
    before = ds.config.read_text()
    add_extra(ds)
    bd.build(cf.load(ds.config), ds.root, ds.out, log=quiet)
    make_draft(ds, server)
    sent = (ds.repo / "solver/COPYING").read_bytes()
    assert server.deps[100]["files"]["COPYING.txt"]["checksum"] == hashlib.md5(sent).hexdigest()
    assert up.status(client(server), package(ds), ds.state, quiet) == []
    (ds.out / "COPYING.txt").write_text("changed")
    with pytest.raises(DatasetError, match="COPYING.txt does not match"):
        package(ds)
    write(ds.config, before)
    git(ds.repo, "commit", "-qam", "no extra")
    bd.build(cf.load(ds.config), ds.root, ds.out, log=quiet)
    make_draft(ds, server)
    assert "COPYING.txt" not in server.deps[100]["files"]


def test_draft_is_updated_when_the_package_changes(built, server):
    make_draft(built, server)
    write(built.docs / "README.md", "# demo, corrected\n")
    git(built.repo, "commit", "-qam", "readme")
    bd.build(cf.load(built.config), built.root, built.out, resume=True, log=quiet)
    server.deps[100]["files"]["stray.txt"] = {"id": "f-stray.txt", "filename": "stray.txt", "filesize": 1,
                                              "checksum": "0"}
    server.calls.clear()
    make_draft(built, server)
    assert sorted(puts(server)) == ["PROVENANCE.json", "README.md", "SHA256SUMS"]
    assert "stray.txt" not in server.deps[100]["files"]


def test_lost_state_entries_are_computed_again(built, server):
    make_draft(built, server)
    write(built.state, json.dumps({"env": "sandbox", "id": 100}))
    server.calls.clear()
    make_draft(built, server)
    assert puts(server) == []


def test_upload_is_repeated_after_a_broken_connection(built, server):
    make_draft(built, server)
    server.deps[100]["files"].pop("case-a.tar")
    waits = []
    c = client(server, waits)
    server.fail = [ConnectionError("reset"), 503]
    c.upload(f"{server.base}/files/100", built.out / "case-a.tar", quiet)
    assert waits == [10, 30]
    assert server.deps[100]["files"]["case-a.tar"]["filesize"] == (built.out / "case-a.tar").stat().st_size


def test_failing_close_does_not_lose_the_record_of_a_sent_file(built, server, stale):
    stale.names = {"case-a.tar"}
    make_draft(built, server)
    assert stale.closed == 1
    sent = json.loads(built.state.read_text())["files"]["case-a.tar"]
    assert sent["md5"] == server.deps[100]["files"]["case-a.tar"]["checksum"]
    server.calls.clear()
    make_draft(built, server)
    assert puts(server) == []


def test_failing_close_does_not_hide_a_broken_connection(built, server, stale):
    make_draft(built, server)
    server.deps[100]["files"].pop("case-a.tar")
    stale.names = {"case-a.tar"}
    waits = []
    c = client(server, waits)
    server.fail = [ConnectionError("reset")]
    c.upload(f"{server.base}/files/100", built.out / "case-a.tar", quiet)
    assert waits == [10] and stale.closed == 2
    assert "case-a.tar" in server.deps[100]["files"]


def test_lost_state_entry_is_computed_again_when_close_fails(built, server, stale):
    make_draft(built, server)
    write(built.state, json.dumps({"env": "sandbox", "id": 100}))
    stale.names = {"case-a.tar"}
    server.calls.clear()
    make_draft(built, server)
    assert puts(server) == [] and stale.closed == 1


@pytest.mark.parametrize("fail, calls", [([400], 1), ([503] * 4, 4)])
def test_errors_are_reported(built, server, fail, calls):
    server.fail = fail
    with pytest.raises(up.ZenodoError, match="HTTP (400|503)"):
        client(server).get(100)
    assert len(server.calls) == calls


def test_creating_a_draft_is_never_repeated(built, server):
    server.fail = [503]
    with pytest.raises(up.ZenodoError, match="503"):
        make_draft(built, server)
    assert server.calls == [("POST", "/deposit/depositions")]


def test_damage_on_the_way_is_noticed(built, server):
    server.corrupt = True
    with pytest.raises(up.ZenodoError, match="md5"):
        make_draft(built, server)


def test_archive_changed_after_the_build_is_noticed(built, server):
    path = built.out / "case-a.tar"
    data = bytearray(path.read_bytes())
    data[600] ^= 1
    path.write_bytes(data)
    with pytest.raises(up.ZenodoError, match="bytes sent do not match"):
        make_draft(built, server)
    path.write_bytes(data + b"0")
    with pytest.raises(DatasetError, match="size or digest"):
        package(built)


def test_token_goes_to_no_other_origin(server):
    with pytest.raises(up.ZenodoError, match="refusing to send the token"):
        client(server)._once("PUT", "https://evil.example/files/1/x")
    assert server.calls == []


def test_token_file_must_be_private(tmp_path):
    path = write(tmp_path / "t", "secret\n")
    path.chmod(0o644)
    with pytest.raises(up.ZenodoError, match="chmod 600"):
        up.read_token(path)
    path.chmod(0o600)
    assert up.read_token(path) == "secret"


def test_state_of_another_environment_is_refused(built, server):
    write(built.state, json.dumps({"env": "production", "id": 1}))
    with pytest.raises(up.ZenodoError, match="belongs to production"):
        make_draft(built, server)


def test_documents_must_belong_to_the_package(built):
    write(built.docs / "description.html", "<p>Something else.</p>\n")
    with pytest.raises(DatasetError, match="description.html: differs"):
        package(built)


@pytest.mark.parametrize("kw, message", [
    ({"allow_dirty": True}, "uncommitted changes"), ({"only": ["b"]}, "only some")])
def test_rehearsals_stay_in_the_sandbox(ds, server, kw, message):
    if "allow_dirty" in kw:
        write(ds.docs / "README.md", "# not committed\n")
    bd.build(cf.load(ds.config), ds.root, ds.out, log=quiet, **kw)
    with pytest.raises(DatasetError, match=message):
        package(ds, "production")
    state = make_draft(ds, server)
    p = package(ds)
    with pytest.raises(up.ZenodoError, match="rehearsal"):
        up.publish(client(server), p, ds.state, state["id"], p.sums_sha256, quiet)
    assert not server.deps[state["id"]]["submitted"]


def test_too_large_package_is_refused(ds):
    text = ds.config.read_text().replace('version = "1.0.0"', 'version = "1.0.0"\nquota_gb = 0.000001')
    ds.config.write_text(text)
    git(ds.repo, "commit", "-qam", "quota")
    bd.build(cf.load(ds.config), ds.root, ds.out, log=quiet)
    with pytest.raises(DatasetError, match="do not fit"):
        package(ds)


def test_publish_needs_the_id_and_the_reviewed_digest(built, server):
    make_draft(built, server)
    p, c = package(built), client(server)
    for confirm, digest in ((None, p.sums_sha256), (99, p.sums_sha256), (100, None), (100, "0" * 64)):
        with pytest.raises(up.ZenodoError, match="refusing to publish"):
            up.publish(c, p, built.state, confirm, digest, quiet)
    assert not server.deps[100]["submitted"]
    state = up.publish(c, p, built.state, 100, p.sums_sha256, quiet)
    assert server.deps[100]["submitted"] and state["doi"] == "10.5072/zenodo.100"
    with pytest.raises(up.ZenodoError, match="already published"):
        up.publish(c, p, built.state, 100, p.sums_sha256, quiet)
    with pytest.raises(up.ZenodoError, match="already published"):
        make_draft(built, server)


@pytest.mark.parametrize("change", [
    lambda d: d["files"].pop("README.md"),
    lambda d: d["files"]["b.tar.xz"].update(checksum="0" * 32),
    lambda d: d["files"].update(x={"id": "x", "filename": "x", "filesize": 1, "checksum": "0"}),
    lambda d: d["metadata"].update(title="Other"),
    lambda d: d["metadata"].update(contributors=[{"name": "X"}]),
    lambda d: d["metadata"]["creators"].append({"name": "X"}),
])
def test_status_and_publish_notice_a_changed_draft(built, server, change):
    make_draft(built, server)
    assert up.status(client(server), package(built), built.state, quiet) == []
    change(server.deps[100])
    assert len(up.status(client(server), package(built), built.state, quiet)) == 1
    p = package(built)
    with pytest.raises(up.ZenodoError, match="differs from the package"):
        up.publish(client(server), p, built.state, 100, p.sums_sha256, quiet)
    assert not server.deps[100]["submitted"]


def test_command_line_from_list_to_draft(ds, capsys, monkeypatch):
    server = FakeZenodo()
    real = up.ZenodoClient
    monkeypatch.setattr(up, "ZenodoClient", lambda base, token: real(base, token, session=server))
    token = write(ds.tmp / "token", "secret")
    token.chmod(0o600)
    common = ["--config", str(ds.config)]
    out = ["--out-dir", str(ds.out)]
    api = ["--token-file", str(token)]
    assert cli.main(["list", *common, "--root", str(ds.root)]) == 0
    assert "10  in 2 archives" in capsys.readouterr().out
    assert cli.main(["draft", *common, *out, *api]) == 1
    assert "was not built" in capsys.readouterr().err
    assert cli.main(["build", *common, *out, "--root", str(ds.root)]) == 0
    assert cli.main(["verify", *out]) == 0
    assert cli.main(["draft", *common, *out, *api]) == 0
    assert cli.main(["status", *common, *out, *api]) == 0
    assert cli.main(["publish", *common, *out, *api]) == 1
    text = capsys.readouterr()
    assert "secret" not in text.out + text.err and "--confirm 100" in text.err

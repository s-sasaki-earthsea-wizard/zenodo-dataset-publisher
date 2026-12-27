# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Syota Sasaki
"""Command line: ``zenodo-dataset list | build | verify | draft | status | publish``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from . import DatasetError, __version__
from . import upload as up
from .build import build, list_files, verify
from .config import load

log = partial(print, flush=True)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="zenodo-dataset", description="Package a dataset and publish it on Zenodo.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def command(name: str, help_: str, *, root: bool = False, out: bool = True, api: bool = False,
                config: bool = True) -> argparse.ArgumentParser:
        c = sub.add_parser(name, help=help_, description=help_)
        if config:
            c.add_argument("--config", type=Path, required=True, help="dataset.toml")
        if root:
            c.add_argument("--root", type=Path, required=True, help="directory that holds the sources")
            c.add_argument("--jobs", type=int, default=8, help="threads that read files (default 8)")
        if out:
            c.add_argument("--out-dir", type=Path, required=True, help="directory of the package")
        if api:
            c.add_argument("--env", choices=sorted(up.API_BASE), default="sandbox", help="default: sandbox")
            c.add_argument("--token-file", type=Path, help="default: ~/.config/zenodo/{sandbox-token,token}")
            c.add_argument("--state", type=Path, help="default: <out-dir>/.state/<env>.json")
        return c

    command("list", "Count the files that would go into each archive.", root=True, out=False)
    b = command("build", "Build the package.", root=True)
    b.add_argument("--only", action="append", default=[], metavar="ARCHIVE",
                   help="build this archive alone (repeatable); the package can then not be published")
    b.add_argument("--resume", action="store_true", help="keep the archives that an earlier build finished")
    b.add_argument("--allow-dirty", action="store_true", help="accept uncommitted changes (sandbox only)")
    command("verify", "Read the package back and check every checksum.", config=False)
    command("draft", "Create or update a draft; publishes nothing.", api=True)
    command("status", "Compare the draft with the package.", api=True)
    u = command("publish", "Publish the draft. Registers a DOI and cannot be undone.", api=True)
    u.add_argument("--confirm", type=int, help="id of the draft")
    u.add_argument("--sums-sha256", help="sha256 of the reviewed SHA256SUMS")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "verify":
            verify(args.out_dir, log)
            return 0
        cfg = load(args.config)
        if args.cmd == "list":
            total = 0
            for spec in cfg.archives:
                n = len(list_files((args.root / spec.source).resolve(), spec, args.jobs))
                total += n
                log(f"{n:8,}  {spec.filename}")
            log(f"{total:8,}  in {len(cfg.archives)} archives")
            return 0
        if args.cmd == "build":
            build(cfg, args.root, args.out_dir, only=args.only, resume=args.resume, allow_dirty=args.allow_dirty,
                  jobs=args.jobs, log=log)
            return 0
        package = up.Package(cfg, args.out_dir, args.env)
        client = up.ZenodoClient(up.API_BASE[args.env], up.read_token(args.token_file or Path(up.TOKEN_FILE[args.env])))
        state = args.state or args.out_dir / ".state" / f"{args.env}.json"
        if args.cmd == "draft":
            up.draft(client, package, state, log)
        elif args.cmd == "status":
            return 1 if up.status(client, package, state, log) else 0
        else:
            up.publish(client, package, state, args.confirm, args.sums_sha256, log)
        return 0
    except (DatasetError, OSError) as e:
        print(f"zenodo-dataset: error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("zenodo-dataset: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

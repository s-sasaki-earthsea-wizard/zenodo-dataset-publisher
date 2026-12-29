# zenodo-dataset-publisher

Packages a research dataset reproducibly and publishes it on [Zenodo](https://zenodo.org/) from the command line.
A repository describes its dataset in one `dataset.toml`; the tool builds the archives, checks them, and keeps a draft on Zenodo in step with them.

It grew out of the scripts that published [doi:10.5281/zenodo.25245718](https://doi.org/10.5281/zenodo.25245718) from [gw150914-einstein-toolkit](https://github.com/s-sasaki-earthsea-wizard/gw150914-einstein-toolkit).

```mermaid
flowchart LR
  T[dataset.toml<br>README, metadata] --> B[build]
  R[(results)] --> B
  B --> P[package<br>archives, documents<br>PROVENANCE, SHA256SUMS]
  P --> V[verify]
  V --> D[draft on the sandbox]
  D --> D2[draft on Zenodo]
  D2 -->|after a review| U[publish: DOI]
```

**Status (v0.2.1):** building and verifying were tried on real simulation output.
`draft` and `status` of v0.2.0 were used on the Zenodo sandbox with a package of 27 archives and 30.8 GB.
`publish` is tested against a fake API and a local HTTP server.

## What it takes care of

- **Reproducible archives.** The same files and configuration give the same bytes: members are sorted, and their time, owner and mode are fixed.
- **Large datasets.** Files are read once and streamed; only a bounded read-ahead is held in memory. Several threads read, which helps with many small files on a network share.
- **Nothing private in the archives.** Every file, and the content of every `.gz` file, is scanned for home directories, mount points (`/mnt/…`, `/Volumes/…`) and keys. A match stops the build. The scan knows these patterns only; it does not replace a look at the files.
- **Complete inputs.** A source must contain the files you `require`, a log can be required to end with a given line, and a damaged `.gz` file is refused.
- **A record that belongs to a commit.** The documents must be committed, and `PROVENANCE.json` names the revision.
- **No publishing by accident.** The sandbox is the default. Publishing needs the id of the draft and the sha256 of the reviewed `SHA256SUMS`, and the files (size, md5) and metadata on the server must match the package.

## Install

Python 3.11 or later. With [uv](https://docs.astral.sh/uv/), run it without installing:

```bash
uvx --from git+https://github.com/s-sasaki-earthsea-wizard/zenodo-dataset-publisher@v0.2.1 zenodo-dataset --help
```

## Token

Create a personal access token with the scopes `deposit:write` and `deposit:actions`.
The sandbox is a separate site with its own account and its own token.

| Site | Create the token at | Save it as |
| --- | --- | --- |
| Sandbox | <https://sandbox.zenodo.org/account/settings/applications/tokens/new/> | `~/.config/zenodo/sandbox-token` |
| Zenodo | <https://zenodo.org/account/settings/applications/tokens/new/> | `~/.config/zenodo/token` |

The file must be readable by you alone (`chmod 600`), or the tool refuses it.
The token is never printed, and it is sent only to the site chosen with `--env`.

## Use it in a repository

Copy [`examples/dataset/`](examples/dataset/) to `zenodo/<name>/` and [`examples/zenodo.mk`](examples/zenodo.mk) to your make files, then edit them.

```text
zenodo/<name>/
  dataset.toml       what goes into which archive
  README.md          the README of the record
  metadata.json      title, creators, licence, keywords, related identifiers (Zenodo deposit metadata)
  description.html   the description of the record
  run-info.json      optional; anything about the runs, copied into PROVENANCE.json
```

```bash
make zenodo-list             # count the files of each archive
make zenodo-package          # build the package (ZENODO_ARGS=--resume goes on after an interruption)
make zenodo-verify           # read everything back and check it
make zenodo-draft            # draft on the sandbox
make zenodo-draft ZENODO_ENV=production
make zenodo-status ZENODO_ENV=production
make zenodo-publish ZENODO_ENV=production CONFIRM=<id> SUMS_SHA256=<sha256>
```

**Publishing registers a DOI and cannot be undone.** Review the draft in the browser first.

### `dataset.toml`

| Key | Meaning |
| --- | --- |
| `[dataset]` `name`, `version`, `repository` | Written to `PROVENANCE.json`; `version` must equal the one in `metadata.json` |
| `[dataset]` `mtime_utc` | Time of every member of the archives, e.g. the end of the last run |
| `[dataset]` `quota_gb` | Size limit checked before an upload, 50 by default |
| `[documents]` | Other names for the documents; `run_info` turns on `run-info.json` |
| `[documents.extra]` | `"COPYING.txt" = "../../solver/COPYING"`: more files of the record, such as the text of a licence. The key is the name on the record, the value the path from `dataset.toml` |
| `[scan]` `patterns`, `allow` | More regular expressions that stop a build; matches to let through |
| `[defaults]` | Values for every archive: the keys of the next row |
| `[[archive]]` `include`, `exclude` | Globs on the path below the source. `*` stays within a directory, `**` does not |
| `[[archive]]` `require` | Globs that must each match a file of the archive |
| `[[archive]]` `last_line` | `{ "log.*" = "End" }`: the last non-empty line of these files must be this |
| `[[archive]]` `compression` | `none` (default; right for files that are already compressed), `gz` or `xz` |
| `[[archive]]` `source`, `name` | The directory below `--root`; the name of the archive and of the directory inside it |

A symlink inside a source stops the build. A source may itself be a symlink.

### The package

```text
<out-dir>/
  <name>.tar ...     each holds <name>/ with the files and their SHA256SUMS
  README.md
  COPYING.txt ...    the extra documents, if any
  PROVENANCE.json    revision, archives (files, sizes, digests), extra documents, run-info.json, packaging details
  SHA256SUMS         every file above; written last, so an interrupted build is not uploaded
  .build/ .state/    notes for --resume and the id of the draft; not uploaded
```

`--resume` keeps an archive when its configuration and its list of files are the same as in the earlier build.
It does not compare the contents: build without it after changing an input.

`--only <archive>` and `--allow-dirty` make a package for a rehearsal. It can go to the sandbox, and it cannot be published.

### Limits

- A record holds at most 100 files and 50 GB by default. More quota can be added to a draft in the browser, up to 200 GB per record ([Zenodo documentation](https://help.zenodo.org/docs/deposit/manage-quota/), read 2026-12-28).
- A new version of a published record is not supported yet.
- The deposit API of Zenodo is used, not the newer records API.

## Development

```bash
make test        # pytest, against a fake API
make lint        # ruff
make check-secrets   # gitleaks over the history
```

## Licence

GPL-2.0-or-later, like the scripts it comes from.
Using the tool does not affect the licence of your dataset.

This repository was developed with AI assistance.

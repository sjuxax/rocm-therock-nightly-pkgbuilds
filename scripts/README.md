# Rebuilding on a newer nightly

The PKGBUILDs in this tree repackage one upstream archive, the
[TheRock](https://github.com/ROCm/TheRock) ROCm SDK nightly tarball, into the
packages Arch normally builds from source. `nightly.py` moves all of them to a
newer nightly and checks the result.

```
uv run scripts/nightly.py update            # show what the newest nightly would change
uv run scripts/nightly.py update --commit   # fetch, preflight, bump, build, verify
```

`uv` reads the dependencies from the script header. Nothing is written to a
PKGBUILD without `--commit`.

## Steps

`update` runs these in order and stops at the first one that fails. Each is
also a subcommand of its own.

| step        | what it does                                                                                   |
| ----------- | ---------------------------------------------------------------------------------------------- |
| `latest`    | Reads the upstream index and prints the newest version for the GPU family in the PKGBUILDs.     |
| `fetch`     | Downloads the tarball into makepkg's `SRCDEST`, resuming a partial download.                    |
| `preflight` | Matches every `_files` array against the tarball's listing. No build needed, takes ~20 s.       |
| `bump`      | Rewrites `pkgver`, the tarball checksum and the `_license_commit` pins, then `.SRCINFO`.        |
| `build`     | Runs `makepkg` where the packages are missing or out of date, one status line per package.      |
| `verify`    | Compares the built archives with the extracted tarball (see below).                             |

Not part of `update`:

| step       | what it does                                                                                      |
| ---------- | ------------------------------------------------------------------------------------------------- |
| `smoke`    | Unpacks the packages into a scratch root and runs the `test.sh` scripts there. Needs the GPU.      |
| `repo`     | Copies the packages into a directory and runs `repo-add`, giving a pacman repository to host.      |
| `publish`  | Uploads packages and database as a GitHub release tagged with the nightly's version.               |
| `srcinfo`  | Regenerates `.SRCINFO` after a PKGBUILD was edited by hand.                                        |
| `rollback` | Restores the PKGBUILDs the last `bump --commit` replaced, from `.nightly/journal/`.                |

## Interrupted and repeated builds

`build`, and so `update`, skips a directory whose packages are already built.
"Built" means every archive in `PKGDEST` is complete and its `.BUILDINFO`
records the checksum of the PKGBUILD now on disk. A bump changes `pkgver` and
the tarball checksum in every PKGBUILD, so a new nightly rebuilds everything,
while rerunning after an interruption or after fixing one PKGBUILD only builds
what is left.

- `--force` rebuilds regardless.
- `--follow` prints makepkg's output as it runs. It is uncoloured, because
  makepkg sees a pipe. The same text goes to `build-logs/<directory>.log` in
  the work directory with or without the flag.
- `--jobs N` (`-j`) sets how many packages build at the same time; the default
  is 8, or the number of CPUs if that is lower. Every build decompresses the
  whole tarball on one core, so the speed-up is close to N. Status lines then
  appear in the order builds finish, numbered by how many are done, and
  `--follow` puts the directory name in front of each line of output.

## Publishing a nightly

```
uv run scripts/nightly.py update --commit
git commit -am "10.4.0a20261215" && git push
uv run scripts/nightly.py publish --commit
```

`publish` refuses to run with uncommitted or unpushed changes, so the release
tag always points at the PKGBUILDs the packages were built from. It needs the
`gh` CLI, logged in. The release is marked latest, which is what
`releases/latest/download/` in the pacman `Server` line follows. Package file
names must not contain `:`, because GitHub rewrites it in asset names; that is
why no PKGBUILD here sets `epoch`.

## When upstream moves files

The PKGBUILDs are the source of truth for which package owns which path. Each
has a `_files` array of bsdtar patterns, relative to the SDK root:

- a pattern that names a directory takes everything below it;
- `*` also matches `/`, so pin globs to a file name prefix (`lib/libfoo.so*`);
- bsdtar fails on a pattern that matches nothing, which is deliberate.

`preflight` reports four things, and `update` refuses to bump while any of
them is non-empty:

- **patterns that match nothing**: upstream removed or renamed something;
  delete or fix the entry.
- **paths claimed by more than one PKGBUILD**: tighten one of the patterns.
- **tarball paths no PKGBUILD claims**: new files. Add them to the `_files` of
  the component they belong to, write a new PKGBUILD, or list them in
  `unpackaged.toml` with the reason they are left out.
- **license sources from a repository the tarball was not built from**: a
  PKGBUILD fetches its license file from a repository that
  `share/therock/therock_manifest.json` no longer pins, usually because
  upstream folded the component into another repository. Point the source URL
  at the file's new home; `bump` fills in the commit and checksum.

`rocm-llvm` is the one split PKGBUILD. It takes all of `lib/llvm` except the
OpenMP runtime, which `rocm-openmp` packages: its `_exclude_files` has to stay
identical to `_files` in `rocm-openmp/PKGBUILD`. `preflight` catches a mismatch
as either a shared or an unclaimed path.

## What `verify` checks

- Every tarball file is in exactly one package or matched by `unpackaged.toml`,
  and no package ships an `/opt/rocm` path the tarball lacks.
- Contents, modes and symlink targets in each package's `.MTREE` equal the
  extracted tarball.
- No symlink in the combined install dangles.
- Every library an ELF file needs is reachable through its package's declared
  `depends` (or `optdepends`, for optional binaries).
- Each archive was built from the PKGBUILD currently on disk, and `.SRCINFO`
  is current.

A new undeclared dependency after a bump means upstream started linking
something new; add it to that PKGBUILD's `depends`.

## Layout

| file              | role                                                          |
| ----------------- | ------------------------------------------------------------- |
| `nightly.py`      | command line and the order of the steps                       |
| `pkgbuilds.py`    | reads what a PKGBUILD declares, edits the lines a bump changes |
| `tarball.py`      | upstream index, download, listing, manifest, ELF scan         |
| `checks.py`       | preflight and the post-build verification                     |
| `smoke.sh`        | staged-root test runner                                       |
| `unpackaged.toml` | tarball paths that deliberately go into no package            |

Scratch data (tarball listing, extracted tree, build logs) lives in
`$BUILDDIR/therock-nightly-work` unless `--workdir` says otherwise.

## Another GPU family

`_amdgpu_family` in every PKGBUILD selects the tarball (`gfx120X-all` here).
The kernel packs under `.kpack/` and a few per-architecture libraries are
matched by glob, so the file lists should carry over, but only `gfx120X-all`
has been built and verified.

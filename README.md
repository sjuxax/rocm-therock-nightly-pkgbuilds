# ROCm nightly packages for Arch Linux

PKGBUILDs that repackage AMD's [TheRock](https://github.com/ROCm/TheRock) ROCm
SDK nightly tarball into the same packages Arch builds from source, installed
to `/opt/rocm`. Nothing is compiled: each PKGBUILD extracts its share of the
upstream binaries.

Every package is named `<arch name>-therock-nightly`, provides the Arch name
and conflicts with it, so `rocblas-therock-nightly` replaces `rocblas` and
whatever depends on `rocblas` keeps working.

**GPU family:** these builds use the `gfx120X-all` tarball (Radeon RX 9060 and
9070 series, AI PRO R9700). The per-GPU kernels for other families are not in
it.

## Installing from the binary repository

Each nightly is published as a GitHub release. Add this to `/etc/pacman.conf`:

```ini
[therock-nightly-gfx120x-all]
SigLevel = Optional TrustAll
Server = https://github.com/sjuxax/rocm-therock-nightly-pkgbuilds/releases/latest/download
```

The packages are not signed, hence the `SigLevel`. Then:

```sh
sudo pacman -Sy
pacman -Slq therock-nightly-gfx120x-all | sudo pacman -S -
```

The second line installs everything; name individual packages instead to
install less. pacman asks before replacing each conflicting Arch package.

To stay on one nightly, point `Server` at its release instead of `latest`:
`.../releases/download/10.4.0a20261214`.

## Building locally

```sh
uv run scripts/nightly.py fetch      # tarball into makepkg's SRCDEST, ~3 GB
uv run scripts/nightly.py build      # makepkg in every directory, 8 at a time
uv run scripts/nightly.py verify     # packages against the tarball
```

or plain `makepkg` in any one directory. Moving to a newer nightly is one
command, `uv run scripts/nightly.py update --commit`; see
[scripts/README.md](scripts/README.md).

## What is here

- **54 directories with a `*-therock-nightly` PKGBUILD**, producing 62 packages
  (`rocm-llvm` is split into nine). Together they own every file in the tarball
  except the bundled `libOpenCL.so`, which would shadow the system ICD loader.
- **`magma`, `hiprt`, `hipfort`, `migraphx`**: unmodified Arch PKGBUILDs. They
  install into `/opt/rocm` too, but the tarball does not contain them, so they
  still build from source against whatever ROCm is installed.
- **`scripts/`**: the tooling that bumps, builds, verifies and publishes.

Things that differ from Arch's packages:

- Upstream bundles its own copies of system libraries under
  `/opt/rocm/lib/rocm_sysdeps` (in `rocm-core-therock-nightly`), so most
  dependencies on system libraries are gone.
- GPU kernels ship as kernel packs in `/opt/rocm/.kpack`.
- `hip-runtime-nvidia` does not exist; the tarball has no CUDA backend.
- `hipfile`, `hrr`, `rdc`, `rocprofiler-compute` and `rocprofiler-systems` have
  no Arch counterpart.

## Provenance and licenses

The PKGBUILDs started from Arch Linux's packaging repositories, which are
0BSD-licensed (see `LICENSE` in each directory). The packaged binaries are
AMD's, under each component's own license, installed to
`/usr/share/licenses/<package>/`.

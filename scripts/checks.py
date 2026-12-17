"""Checks that the PKGBUILDs and the packages built from them still match the tarball."""

import gzip
import hashlib
import os
import posixpath
import re
import subprocess
import tomllib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from rich.console import Console
from rich.table import Table

import pkgbuilds
import tarball as sdk

console = Console()
PREFIX = "opt/rocm/"


def load_exceptions(path: Path) -> list[tuple[str, re.Pattern]]:
    """(reason, pattern) for every tarball path that is meant to be in no package."""
    data = tomllib.loads(path.read_text())
    entries = data.get("skip", []) + data.get("relocated", [])
    return [(entry["reason"], sdk.compile_pattern(p)) for entry in entries for p in entry["paths"]]


def _exception_for(path: str, exceptions: list[tuple[str, re.Pattern]]) -> str | None:
    return next((reason for reason, rx in exceptions if rx.match(path)), None)


def _show(title: str, lines: list[str], limit: int = 25) -> None:
    if not lines:
        return
    console.print(f"[bold red]{title}[/bold red] ({len(lines)})")
    for line in lines[:limit]:
        console.print(f"  {line}", highlight=False)
    if len(lines) > limit:
        console.print(f"  … {len(lines) - limit} more")


# ---- before building: PKGBUILD file lists against the tarball listing ------------------


def preflight(declared: list[pkgbuilds.Declared], members: list[sdk.Member],
              exceptions: list[tuple[str, re.Pattern]], pins: dict[str, str]) -> int:
    """Find tarball paths no PKGBUILD claims, paths claimed twice, patterns that match nothing,
    and license sources whose repository the tarball's manifest (`pins`) no longer names."""
    files = [m.path for m in members if m.kind != "dir"]
    all_paths = [m.path for m in members]
    owners: dict[str, list[str]] = defaultdict(list)
    dead = []
    unpinned = []
    for pkg in declared:
        for source in pkg.sources:
            repository = pkgbuilds.pinned_repository(source)
            if repository and repository not in pins:
                unpinned.append(f"{pkg.name}: {repository}")
        excludes = [sdk.compile_pattern(p) for p in pkg.excludes]
        for pattern in pkg.includes:
            rx = sdk.compile_pattern(pattern)
            # an empty directory is a legitimate match, so test against every member
            if not any(rx.match(p) for p in all_paths):
                dead.append(f"{pkg.name}: {pattern}")
        includes = [sdk.compile_pattern(p) for p in pkg.includes]
        for path in files:
            if any(rx.match(path) for rx in includes) and not any(rx.match(path) for rx in excludes):
                owners[path].append(pkg.name)

    shared = [f"{path}: {', '.join(names)}" for path, names in sorted(owners.items()) if len(names) > 1]
    unclaimed = [p for p in files if p not in owners and not _exception_for(p, exceptions)]
    _show("patterns that match nothing in the tarball", dead)
    _show("paths claimed by more than one PKGBUILD", shared)
    _show("tarball paths no PKGBUILD claims", _grouped(unclaimed))
    _show("license sources from a repository the tarball was not built from", unpinned)
    console.print(f"preflight: {len(files)} tarball files, {len(owners)} claimed, "
                  f"{len(files) - len(owners) - len(unclaimed)} deliberately unpackaged, {len(unclaimed)} unclaimed")
    return len(dead) + len(shared) + len(unclaimed) + len(unpinned)


def _grouped(paths: list[str], depth: int = 3) -> list[str]:
    """Collapse a long path list to `count  prefix/…` lines."""
    counts: dict[str, int] = defaultdict(int)
    for path in paths:
        parts = path.split("/")
        counts["/".join(parts[:depth]) + ("/…" if len(parts) > depth else "")] += 1
    return [f"{count:>6}  {prefix}" for prefix, count in sorted(counts.items())]


# ---- after building: package contents against the extracted tarball -----------------------


def _archive_member(archive: Path, name: str) -> bytes:
    return subprocess.run(["bsdtar", "-xOf", str(archive), name], capture_output=True, check=True).stdout


def build_is_current(directory: Path) -> bool:
    """True when every archive of this PKGBUILD exists, is complete and was built from the PKGBUILD on disk.

    makepkg records the PKGBUILD's sha256 in .BUILDINFO. A new nightly changes pkgver and the
    tarball checksum, so it changes that hash as well.
    """
    digest = hashlib.sha256((directory / "PKGBUILD").read_bytes()).hexdigest()
    for archive in pkgbuilds.package_archives(directory):
        if not archive.exists():
            return False
        # An interrupted makepkg leaves a truncated archive. .BUILDINFO is stored first and still
        # reads fine from it; only listing the whole archive notices the missing tail.
        listing = subprocess.run(["bsdtar", "-tf", str(archive)], capture_output=True)
        buildinfo = subprocess.run(["bsdtar", "-xOf", str(archive), ".BUILDINFO"], capture_output=True)
        if listing.returncode or f"pkgbuild_sha256sum = {digest}".encode() not in buildinfo.stdout:
            return False
    return True


def _unescape(name: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), name)


def read_mtree(archive: Path) -> dict[str, dict[str, str]]:
    """path -> attributes from the package's .MTREE."""
    entries: dict[str, dict[str, str]] = {}
    defaults: dict[str, str] = {}
    for line in gzip.decompress(_archive_member(archive, ".MTREE")).decode().splitlines():
        if line.startswith("/set"):
            defaults.update(kv.split("=", 1) for kv in line.split()[1:])
        elif line.startswith("./"):
            name, *attrs = line.split()
            entry = dict(defaults)
            entry.update(kv.split("=", 1) for kv in attrs)
            entries[_unescape(name)[2:]] = entry
    return entries


class Built:
    """The built archives and who owns which /opt/rocm path."""

    def __init__(self, directories: list[Path]):
        self.archives: dict[str, Path] = {}
        self.missing: list[str] = []
        for directory in directories:
            for archive in pkgbuilds.package_archives(directory):
                if archive.exists():
                    self.archives[pkgbuilds.archive_pkgname(archive)] = archive
                else:
                    self.missing.append(archive.name)
        self.owners: dict[str, list[str]] = defaultdict(list)
        self.entries: dict[str, dict[str, str]] = {}
        self.outside: dict[str, int] = defaultdict(int)
        with ThreadPoolExecutor(max_workers=8) as pool:
            mtrees = dict(zip(self.archives, pool.map(read_mtree, self.archives.values())))
        for name, mtree in mtrees.items():
            for path, entry in mtree.items():
                if path.startswith(PREFIX):
                    relative = path.removeprefix(PREFIX)
                    self.entries[relative] = entry
                    if entry.get("type") != "dir":
                        self.owners[relative].append(name)
                elif entry.get("type") != "dir" and not path.startswith("."):
                    self.outside[name] += 1


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def verify_contents(built: Built, members: list[sdk.Member], tree: Path,
                    exceptions: list[tuple[str, re.Pattern]]) -> int:
    """Every tarball file in exactly one package, byte for byte, and nothing dangling."""
    tar_files = [m.path for m in members if m.kind != "dir"]
    tar_set = set(tar_files)

    _show("packages that were not built", built.missing)
    duplicated = [f"{p}: {', '.join(o)}" for p, o in sorted(built.owners.items()) if len(o) > 1]
    extra = [f"{p} ({built.owners[p][0]})" for p in sorted(built.owners) if p not in tar_set]
    lost = [p for p in tar_files if p not in built.owners and not _exception_for(p, exceptions)]
    _show("paths in several packages", duplicated)
    _show("packaged /opt/rocm paths the tarball does not have", extra)
    _show("tarball paths in no package", _grouped(lost))

    def compare(relative: str) -> str | None:
        entry, source = built.entries[relative], tree / relative
        if entry.get("type") == "link":
            if not source.is_symlink() or os.readlink(source) != _unescape(entry["link"]):
                return f"symlink differs: {relative}"
            return None
        if source.is_symlink() or not source.is_file():
            return f"type differs: {relative}"
        if int(entry["mode"], 8) != source.stat().st_mode & 0o7777:
            return f"mode differs: {relative}"
        if entry["sha256digest"] != _sha256(source):
            return f"content differs: {relative}"
        return None

    with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
        differing = [m for m in pool.map(compare, [p for p in built.owners if p in tar_set]) if m]
    _show("files that differ from the tarball", differing)

    installed = set(built.entries)
    dangling = []
    for relative, entry in built.entries.items():
        if entry.get("type") != "link":
            continue
        target = _unescape(entry["link"])
        if target.startswith("/opt/rocm/"):
            resolved = target.removeprefix("/opt/rocm/")
        elif target.startswith("/"):
            continue
        else:
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(relative), target))
        if resolved not in installed:
            dangling.append(f"{relative} -> {target} ({built.owners[relative][0]})")
    _show("dangling symlinks", sorted(dangling))

    skipped = len(tar_files) - len([p for p in tar_files if p in built.owners]) - len(lost)
    console.print(f"contents: {len(built.archives)} packages, {len(tar_files)} tarball files, "
                  f"{len(tar_files) - skipped - len(lost)} packaged, {skipped} deliberately left out")
    return len(built.missing) + len(duplicated) + len(extra) + len(lost) + len(differing) + len(dangling)


def package_table(built: Built) -> Table:
    table = Table(title="built packages")
    for column, justify in (("package", "left"), ("/opt/rocm files", "right"), ("elsewhere", "right"), ("MiB", "right")):
        table.add_column(column, justify=justify)
    counts: dict[str, int] = defaultdict(int)
    for owners in built.owners.values():
        counts[owners[0]] += 1
    for name, archive in sorted(built.archives.items()):
        table.add_row(name, str(counts[name]), str(built.outside[name]), f"{archive.stat().st_size / 2**20:.1f}")
    return table


# ---- declared dependencies against what the ELF files link ---------------------------------


def _pkginfo(archive: Path) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = defaultdict(list)
    for line in _archive_member(archive, ".PKGINFO").decode().splitlines():
        if " = " in line:
            key, value = line.split(" = ", 1)
            fields[key].append(value)
    return fields


def _name(dependency: str) -> str:
    """`foo>=1.2` or `foo: why` -> `foo`."""
    return re.split(r"[<>=:]", dependency)[0].strip()


def verify_dependencies(built: Built, elf: dict[str, dict]) -> int:
    """Each library an ELF needs has to be reachable through its package's declared dependencies."""
    depends: dict[str, set[str]] = {}
    optional: dict[str, set[str]] = {}
    provider: dict[str, str] = {}
    for name, archive in built.archives.items():
        info = _pkginfo(archive)
        depends[name] = {_name(d) for d in info["depend"]}
        optional[name] = {_name(d) for d in info["optdepend"]}
        provider[name] = name
        for provided in info["provides"]:
            provider[_name(provided)] = name

    def closure(name: str) -> tuple[set[str], set[str]]:
        ours, system, todo = set(), set(), [name]
        while todo:
            for dependency in depends[todo.pop()]:
                target = provider.get(dependency)
                if target is None:
                    system.add(dependency)
                elif target not in ours:
                    ours.add(target)
                    todo.append(target)
        return ours, system

    links = {p: _unescape(e["link"]) for p, e in built.entries.items() if e.get("type") == "link"}

    def resolve(path: str) -> str | None:
        for _ in range(10):
            if path in links:
                target = links[path]
                path = (target.removeprefix("/opt/rocm/") if target.startswith("/")
                        else posixpath.normpath(posixpath.join(posixpath.dirname(path), target)))
            else:
                return path if path in built.owners else None
        return None

    system_cache: dict[str, set[str]] = {}

    def system_names(soname: str) -> set[str]:
        """The installed package owning a system library, plus everything it provides."""
        if soname not in system_cache:
            owner = subprocess.run(["pacman", "-Qoq", f"/usr/lib/{soname}"], capture_output=True, text=True).stdout.strip()
            names = {owner} if owner else set()
            if owner:
                info = subprocess.run(["pacman", "-Qi", owner], capture_output=True, text=True).stdout
                provides = re.search(r"^Provides\s*:\s*(.*)$", info, re.MULTILINE)
                names |= {_name(p) for p in provides.group(1).split()} if provides else set()
            system_cache[soname] = names
        return system_cache[soname]

    undeclared: dict[tuple[str, str], list[str]] = defaultdict(list)
    unresolved: dict[str, list[str]] = defaultdict(list)
    for path, info in sorted(elf.items()):
        owners = built.owners.get(path)
        if not owners:
            continue
        pkg = owners[0]
        ours, system = closure(pkg)
        here = posixpath.dirname(path)
        # /opt/rocm/lib is on the ld.so.conf path, so it resolves what RUNPATH does not
        search = [posixpath.normpath(e.replace("$ORIGIN", here)) for e in info["runpath"].split(":") if e] + ["lib"]
        for soname in info["needed"]:
            found = next((r for d in search if (r := resolve(f"{d}/{soname}"))), None)
            if found:
                target = built.owners[found][0]
                if target != pkg and target not in ours:
                    undeclared[(pkg, target)].append(f"{path} -> {soname}")
                continue
            names = system_names(soname)
            if not names:
                unresolved[soname].append(path)
            # glibc is part of every installation; optdepends cover optional binaries
            elif "glibc" not in names and not names & (system | optional[pkg]):
                undeclared[(pkg, sorted(names)[0])].append(f"{path} -> {soname}")

    _show("undeclared dependencies",
          [f"{pkg} needs {target}: {uses[0]} (+{len(uses) - 1})" for (pkg, target), uses in sorted(undeclared.items())])
    if unresolved:
        # upstream test binaries without a usable RUNPATH, or interpreters this host lacks
        console.print(f"[dim]libraries found nowhere (not counted as errors): "
                      f"{', '.join(f'{s} ×{len(u)}' for s, u in sorted(unresolved.items()))}[/dim]", highlight=False)
    console.print(f"dependencies: {len(undeclared)} undeclared")
    return len(undeclared)


# ---- were the archives built from the PKGBUILDs on disk? -------------------------------------


def verify_provenance(directories: list[Path]) -> int:
    stale = []
    for directory in directories:
        digest = hashlib.sha256((directory / "PKGBUILD").read_bytes()).hexdigest()
        srcinfo = directory / ".SRCINFO"
        if not srcinfo.exists() or srcinfo.read_text() != pkgbuilds.printsrcinfo(directory):
            stale.append(f"{directory.name}/.SRCINFO is out of date")
        for archive in pkgbuilds.package_archives(directory):
            if not archive.exists():
                continue
            buildinfo = _archive_member(archive, ".BUILDINFO").decode()
            if f"pkgbuild_sha256sum = {digest}" not in buildinfo:
                stale.append(f"{archive.name} was built from a different PKGBUILD")
    _show("stale artifacts", stale)
    console.print(f"provenance: {len(stale)} stale")
    return len(stale)

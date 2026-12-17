#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["rich"]
# ///
"""Move the *-therock-nightly PKGBUILDs to a newer TheRock nightly and rebuild them.

    nightly.py update            show what the newest nightly would change
    nightly.py update --commit   fetch it, bump every PKGBUILD, build, verify

`update` chains the steps below; each can also be run on its own. Nothing is
written to a PKGBUILD without --commit, and every bump is journaled so
`rollback` can undo it.
"""

import argparse
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

import checks
import pkgbuilds
import tarball as sdk

console = Console()
log = logging.getLogger("nightly")
SCRIPTS = Path(__file__).resolve().parent
# every PKGBUILD carries the same version and GPU family; this one is read as the reference
REFERENCE = "rocm-core"
# Each makepkg spends its time decompressing the tarball on one core, so builds scale with cores
DEFAULT_JOBS = min(8, os.cpu_count() or 1)


def reference() -> pkgbuilds.Declared:
    return pkgbuilds.declared(pkgbuilds.ROOT / REFERENCE)


def local_tarball(family: str, version: str) -> Path:
    return pkgbuilds.makepkg_config()["SRCDEST"] / sdk.tarball_name(family, version)


def work_dir(args: argparse.Namespace) -> Path:
    """Scratch space for the tarball listing, the extracted tree and the smoke-test root."""
    if args.workdir:
        return args.workdir
    return pkgbuilds.makepkg_config().get("BUILDDIR", Path("/tmp")) / "therock-nightly-work"


def newest_version(family: str) -> str:
    versions = sdk.available_versions(family)
    if not versions:
        sys.exit(f"no nightly tarball for {family} at {sdk.INDEX_URL}")
    return versions[-1]


# ---- steps ----------------------------------------------------------------------------


def cmd_latest(args: argparse.Namespace) -> int:
    current = reference()
    newest = newest_version(current.family)
    console.print(f"family   {current.family}\ncurrent  {current.pkgver}\nnewest   {newest}", highlight=False)
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    current = reference()
    version = args.version or newest_version(current.family)
    path = sdk.fetch(current.family, version, pkgbuilds.makepkg_config()["SRCDEST"])
    log.info("tarball: %s", path)
    return 0


def cmd_preflight(args: argparse.Namespace) -> int:
    current = reference()
    path = local_tarball(current.family, args.version or current.pkgver)
    return preflight(path, args)


def preflight(path: Path, args: argparse.Namespace) -> int:
    log.info("listing %s", path.name)
    members = sdk.listing(path, work_dir(args))
    declared = [pkgbuilds.declared(d) for d in pkgbuilds.converted_dirs(only=args.only)]
    exceptions = checks.load_exceptions(SCRIPTS / "unpackaged.toml")
    return checks.preflight(declared, members, exceptions, sdk.pinned_commits(path))


def _license_file_checksums(url: str, cache: Path) -> dict[str, str]:
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not cache.exists():
        urllib.request.urlretrieve(url, cache)
    return sdk.checksums(cache)


def cmd_bump(args: argparse.Namespace) -> int:
    current = reference()
    version = args.version or newest_version(current.family)
    return bump(current.family, version, args)


def bump(family: str, version: str, args: argparse.Namespace) -> int:
    """Point every PKGBUILD at `version`: pkgver, tarball checksum and license commit pins."""
    path = local_tarball(family, version)
    directories = pkgbuilds.converted_dirs(only=args.only)
    table = Table(title=f"bump to {version}" + ("" if args.commit else " (dry run)"))
    for column in ("PKGBUILD", "field", "before", "after"):
        table.add_column(column, overflow="fold")
    plain: list[str] = []

    def record(directory: str, name: str, before: str, after: str) -> None:
        if before != after:
            table.add_row(directory, name, before, after)
            plain.extend([f"{directory}  {name}", f"  - {before}", f"  + {after}"])

    if not path.exists():
        # checksums and pins come out of the tarball, so without it only the version is known
        for directory in directories:
            record(directory.name, "pkgver", pkgbuilds.declared(directory).pkgver, version)
        _print_changes(table, plain, args)
        log.warning("%s is not downloaded yet; checksums and license pins are filled in by `fetch` + `bump --commit`",
                    path.name)
        return 0

    log.info("hashing %s", path.name)
    tarball_sums = sdk.checksums(path)
    pins = sdk.pinned_commits(path)
    # Work out every new PKGBUILD before writing any, so a failure cannot leave the tree half bumped
    planned: list[tuple[Path, str]] = []
    for directory in directories:
        old = pkgbuilds.declared(directory)
        pkgbuild = directory / "PKGBUILD"
        text = original = pkgbuild.read_text()
        algorithm = pkgbuilds.checksum_algorithm(text)
        sums = pkgbuilds.checksums(text)

        text = pkgbuilds.replace_assignment(text, "pkgver", version)
        if old.pkgver != version:
            text = pkgbuilds.replace_assignment(text, "pkgrel", "1")
        record(directory.name, "pkgver", old.pkgver, version)

        for index, source in enumerate(old.sources):
            if source.endswith(old.tarball):
                text = pkgbuilds.replace_checksum(text, index, tarball_sums[algorithm])
                record(directory.name, algorithm, sums[index], tarball_sums[algorithm])
            elif "raw.githubusercontent.com/" in source:
                # a license file pinned to the commit this SDK was built from
                url = source.split("::", 1)[1]
                repository = pkgbuilds.pinned_repository(source)
                if repository not in pins:
                    log.error("%s: the tarball manifest pins no commit for %s", directory.name, repository)
                    return 1
                new_url = url.replace(old.license_commit, pins[repository])
                license_sums = _license_file_checksums(
                    new_url, work_dir(args) / "licenses" / f"{directory.name}-{pins[repository]}")
                text = pkgbuilds.replace_assignment(text, "_license_commit", pins[repository])
                text = pkgbuilds.replace_checksum(text, index, license_sums[algorithm])
                record(directory.name, "_license_commit", old.license_commit, pins[repository])
                record(directory.name, f"license {algorithm}", sums[index], license_sums[algorithm])

        if text != original:
            planned.append((directory, text))

    _print_changes(table, plain, args)
    if args.commit and planned:
        entry = pkgbuilds.journal_dir() / datetime.now().strftime("%Y%m%d-%H%M%S")
        for directory, text in planned:
            pkgbuilds.journal_save(entry, directory)
            (directory / "PKGBUILD").write_text(text)
            (directory / ".SRCINFO").write_text(pkgbuilds.printsrcinfo(directory))
        log.info("%d PKGBUILDs rewritten; previous versions saved in %s", len(planned), entry)
    elif planned:
        log.info("%d PKGBUILDs would change; rerun with --commit to write them", len(planned))
    else:
        log.info("every PKGBUILD already matches %s", version)
    return 0


def _print_changes(table: Table, plain: list[str], args: argparse.Namespace) -> None:
    if args.plain:
        print("\n".join(plain))
    elif table.row_count:
        console.print(table)


def cmd_rollback(args: argparse.Namespace) -> int:
    entries = sorted(p for p in pkgbuilds.journal_dir().glob("*") if p.is_dir())
    if not entries:
        sys.exit("the journal is empty")
    entry = pkgbuilds.journal_dir() / args.entry if args.entry else entries[-1]
    if not args.commit:
        console.print(f"would restore {len(list(entry.glob('*/*')))} files from {entry} (rerun with --commit)")
        return 0
    for name in pkgbuilds.journal_restore(entry):
        log.info("restored %s", name)
    return 0


def run_makepkg(directory: Path, log_file: Path, follow: bool, prefix: str = "") -> int:
    """Build one PKGBUILD. makepkg's output goes to `log_file` and, with `follow`, to the terminal too,
    each line behind `prefix`."""
    # --force:  an archive that exists but is out of date has to be replaced
    # --nodeps: package() only unpacks files, so the runtime depends need not be installed here
    # --clean:  the unpacked payload would otherwise pile up in BUILDDIR
    command = ["makepkg", "--force", "--cleanbuild", "--clean", "--nodeps", "--log"]
    with log_file.open("w") as output:
        if not follow:
            return subprocess.run(command, cwd=directory, stdin=subprocess.DEVNULL, stdout=output,
                                  stderr=subprocess.STDOUT).returncode
        process = subprocess.Popen(command, cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="replace")
        assert process.stdout is not None  # it is a pipe, as requested above
        for line in process.stdout:
            output.write(line)
            # Console.out prints verbatim and takes the console's lock, so lines of parallel
            # builds do not run into each other
            console.out(prefix + line, end="", highlight=False)
        return process.wait()


def build_directory(directory: Path, logs: Path, args: argparse.Namespace) -> tuple[str, float]:
    """Build one directory unless it is up to date. Returns the status and the seconds it took."""
    # Skipping what is already built is what lets an interrupted run pick up where it stopped
    if not args.force and checks.build_is_current(directory):
        return "up to date", 0.0
    if args.follow:
        console.print(f"{directory.name}: building", highlight=False)
    # With several builds at once, the name in front of a line says whose output it is
    prefix = f"{directory.name}: " if args.jobs > 1 else ""
    started = time.monotonic()
    returncode = run_makepkg(directory, logs / f"{directory.name}.log", args.follow, prefix)
    return ("OK" if returncode == 0 else "FAILED"), time.monotonic() - started


def cmd_build(args: argparse.Namespace) -> int:
    directories = pkgbuilds.converted_dirs(only=args.only)
    logs = work_dir(args) / "build-logs"
    logs.mkdir(parents=True, exist_ok=True)
    # makepkg downloads a missing tarball itself, but parallel builds would all write the same file
    current = reference()
    if not local_tarball(current.family, current.pkgver).exists():
        sdk.fetch(current.family, current.pkgver, pkgbuilds.makepkg_config()["SRCDEST"])

    failed = []
    # Threads are enough: each one only waits for its makepkg process
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        futures = {executor.submit(build_directory, directory, logs, args): directory for directory in directories}
        try:
            # The number counts finished directories; with parallel builds they finish out of order
            for finished, future in enumerate(as_completed(futures), 1):
                name = futures[future].name
                status, seconds = future.result()
                took = "" if status == "up to date" else f" ({seconds:.0f}s)"
                console.print(f"[{finished:02d}/{len(directories):02d}] {name}: {status}{took}", highlight=False)
                if status == "FAILED":
                    failed.append(name)
        except BaseException:
            # On Ctrl-C the running makepkgs get the signal from the terminal themselves. What is
            # still queued must not start, or leaving the `with` block would wait for all of it.
            executor.shutdown(wait=False, cancel_futures=True)
            raise
    if failed:
        log.error("failed: %s (logs in %s)", " ".join(failed), logs)
    return len(failed)


def cmd_verify(args: argparse.Namespace) -> int:
    current = reference()
    path = local_tarball(current.family, current.pkgver)
    directories = pkgbuilds.converted_dirs()
    exceptions = checks.load_exceptions(SCRIPTS / "unpackaged.toml")
    members = sdk.listing(path, work_dir(args))

    tree = args.tree or work_dir(args) / "tree"
    if not args.tree:
        if tree.exists():
            shutil.rmtree(tree)
        log.info("extracting %s to %s", path.name, tree)
        sdk.extract(path, tree)
    try:
        log.info("reading package manifests")
        built = checks.Built(directories)
        errors = checks.verify_contents(built, members, tree, exceptions)
        log.info("scanning ELF files")
        errors += checks.verify_dependencies(built, sdk.elf_scan(tree))
        errors += checks.verify_provenance(directories)
        if args.table:
            console.print(checks.package_table(built))
    finally:
        if not args.tree and not args.keep:
            shutil.rmtree(tree)
    console.print("[bold green]verify: OK[/bold green]" if not errors else f"[bold red]verify: {errors} problems[/bold red]")
    return errors


def cmd_smoke(args: argparse.Namespace) -> int:
    stage = work_dir(args) / "stage"
    if stage.exists():
        shutil.rmtree(stage)
    try:
        result = subprocess.run(["bash", str(SCRIPTS / "smoke.sh"), str(pkgbuilds.ROOT), str(stage),
                                 str(work_dir(args) / "smoke-logs"), *(args.only or [])])
    finally:
        if not args.keep:
            shutil.rmtree(stage, ignore_errors=True)
    return result.returncode


def repo_name(args: argparse.Namespace) -> str:
    """The packages only carry kernels for one GPU family, so the repository is named after it."""
    return args.name or f"therock-nightly-{reference().family.lower()}"


def built_archives() -> list[Path] | None:
    archives = [a for d in pkgbuilds.converted_dirs() for a in pkgbuilds.package_archives(d)]
    missing = [a.name for a in archives if not a.exists()]
    if missing:
        log.error("not built: %s", " ".join(missing))
        return None
    return archives


def write_repo(directory: Path, name: str, archives: list[Path], sign: bool = False) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    for archive in archives:
        shutil.copy2(archive, directory / archive.name)
    # --new skips archives already in the database, --remove deletes the superseded package files
    command = ["repo-add", "--new", "--remove", *(["--sign"] if sign else []), str(directory / f"{name}.db.tar.zst")]
    return subprocess.run(command + [str(directory / a.name) for a in archives], stdout=subprocess.DEVNULL).returncode


def cmd_repo(args: argparse.Namespace) -> int:
    """Collect the built packages into a pacman repository directory."""
    archives = built_archives()
    if archives is None:
        return 1
    name = repo_name(args)
    if not args.commit:
        console.print(f"would copy {len(archives)} packages to {args.dir} and write {name}.db (rerun with --commit)")
        return 0
    return write_repo(args.dir, name, archives, args.sign)


def cmd_srcinfo(args: argparse.Namespace) -> int:
    """Regenerate .SRCINFO after a PKGBUILD was edited by hand."""
    for directory in pkgbuilds.converted_dirs(only=args.only):
        srcinfo, fresh = directory / ".SRCINFO", pkgbuilds.printsrcinfo(directory)
        if not srcinfo.exists() or srcinfo.read_text() != fresh:
            srcinfo.write_text(fresh)
            log.info("%s/.SRCINFO rewritten", directory.name)
    return 0


def _git(*arguments: str) -> str:
    return subprocess.run(["git", "-C", str(pkgbuilds.ROOT), *arguments], capture_output=True, text=True,
                          check=True).stdout.strip()


def cmd_publish(args: argparse.Namespace) -> int:
    """Upload the packages and the repository database as a GitHub release named after the nightly.

    pacman reads the newest one through GitHub's releases/latest/download/ redirect.
    """
    current = reference()
    tag, name = current.pkgver, repo_name(args)
    archives = built_archives()
    if archives is None:
        return 1
    # the release tag has to point at the PKGBUILDs these archives were built from
    if _git("status", "--porcelain"):
        log.error("uncommitted changes; commit them before publishing")
        return 1
    if _git("rev-list", "--count", "@{upstream}..HEAD") != "0":
        log.error("HEAD is not pushed; push before publishing")
        return 1
    if checks.verify_provenance(pkgbuilds.converted_dirs()):
        return 1

    size = sum(a.stat().st_size for a in archives) / 2**30
    if not args.commit:
        console.print(f"would create release {tag} with {len(archives)} packages ({size:.1f} GiB) and "
                      f"{name}.db / {name}.files (rerun with --commit)", highlight=False)
        return 0

    staging = work_dir(args) / "repo"
    if staging.exists():
        shutil.rmtree(staging)
    try:
        if write_repo(staging, name, archives):
            return 1
        pins = sdk.manifest(local_tarball(current.family, current.pkgver))
        notes = (f"ROCm SDK nightly `{tag}` for `{current.family}`, repackaged from "
                 f"{sdk.INDEX_URL}{current.tarball}\n\nTheRock commit: `{pins['the_rock_commit']}`")
        # .db and .files are what pacman asks for; repo-add leaves them as links to the .tar.zst files
        assets = [str(staging / a.name) for a in archives] + [str(staging / f"{name}.db"), str(staging / f"{name}.files")]
        log.info("uploading %d assets (%.1f GiB)", len(assets), size)
        return subprocess.run(["gh", "release", "create", tag, "--title", f"{tag} ({current.family})", "--notes", notes,
                               "--target", _git("rev-parse", "HEAD"), "--latest", *assets],
                              cwd=pkgbuilds.ROOT).returncode
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def cmd_update(args: argparse.Namespace) -> int:
    current = reference()
    version = args.version or newest_version(current.family)
    console.print(f"current {current.pkgver}, target {version}", highlight=False)
    if not args.commit:
        return bump(current.family, version, args)

    path = sdk.fetch(current.family, version, pkgbuilds.makepkg_config()["SRCDEST"])
    # stop before touching anything when the new tarball's layout no longer fits the file lists
    if preflight(path, args):
        log.error("fix the _files arrays (or scripts/unpackaged.toml) for the new layout, then rerun")
        return 1
    if bump(current.family, version, args) or cmd_build(args):
        return 1
    return cmd_verify(args)


def job_count(text: str) -> int:
    jobs = int(text)
    if jobs < 1:
        raise argparse.ArgumentTypeError("needs at least 1")
    return jobs


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", handlers=[RichHandler(show_path=False)])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workdir", type=Path, help="scratch directory (default: $BUILDDIR/therock-nightly-work)")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, handler, help_text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        sub.set_defaults(handler=handler, only=None, version=None, commit=False, plain=False, keep=False,
                         tree=None, table=False, force=False, follow=False, jobs=DEFAULT_JOBS)
        return sub

    def with_selection(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--only", nargs="+", metavar="DIR", help="restrict to these PKGBUILD directories")

    def with_version(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--version", help="nightly version, e.g. 10.4.0a20261214 (default: the newest)")

    def with_commit(sub: argparse.ArgumentParser, what: str) -> None:
        sub.add_argument("--commit", action="store_true", help=what)

    def with_build_options(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--force", action="store_true", help="rebuild packages that are already up to date")
        sub.add_argument("--follow", action="store_true", help="show makepkg's output while it runs")
        sub.add_argument("-j", "--jobs", type=job_count, metavar="N", default=DEFAULT_JOBS,
                         help=f"packages to build at the same time (default: {DEFAULT_JOBS})")

    add("latest", cmd_latest, "show the current and the newest upstream version")
    with_version(add("fetch", cmd_fetch, "download the tarball into makepkg's SRCDEST"))

    sub = add("preflight", cmd_preflight, "check the PKGBUILD file lists against a tarball, without building")
    sub.add_argument("--version", help="version of an already downloaded tarball (default: the PKGBUILDs' pkgver)")
    with_selection(sub)

    sub = add("bump", cmd_bump, "rewrite pkgver, checksums and license pins")
    with_version(sub)
    with_selection(sub)
    with_commit(sub, "write the PKGBUILDs and .SRCINFO files")
    sub.add_argument("--plain", action="store_true", help="line-oriented output for narrow terminals")

    sub = add("rollback", cmd_rollback, "restore the PKGBUILDs a bump replaced")
    sub.add_argument("entry", nargs="?", help="journal entry (default: the latest)")
    with_commit(sub, "actually restore")

    sub = add("build", cmd_build, "run makepkg where the packages are missing or out of date")
    with_selection(sub)
    with_build_options(sub)

    sub = add("verify", cmd_verify, "compare the built packages with the tarball")
    sub.add_argument("--tree", type=Path, help="an already extracted tarball to compare against")
    sub.add_argument("--keep", action="store_true", help="keep the extracted tree")
    sub.add_argument("--table", action="store_true", help="also list every package with its size")

    sub = add("smoke", cmd_smoke, "run the test.sh scripts against the packages in a scratch root (needs the GPU)")
    with_selection(sub)
    sub.add_argument("--keep", action="store_true", help="keep the scratch root")

    sub = add("repo", cmd_repo, "collect the packages into a pacman repository directory")
    sub.add_argument("dir", type=Path)
    sub.add_argument("--name", help="repository name (default: therock-nightly-<gpu family>)")
    sub.add_argument("--sign", action="store_true", help="sign the database with the makepkg GPG key")
    with_commit(sub, "copy the packages and write the database")

    sub = add("publish", cmd_publish, "upload packages and database as a GitHub release for this nightly")
    sub.add_argument("--name", help="repository name (default: therock-nightly-<gpu family>)")
    with_commit(sub, "create the release")

    with_selection(add("srcinfo", cmd_srcinfo, "regenerate .SRCINFO after editing a PKGBUILD by hand"))

    sub = add("update", cmd_update, "fetch, preflight, bump, build and verify in one go")
    with_version(sub)
    with_commit(sub, "do it; without this only the planned bump is shown")
    with_build_options(sub)
    sub.add_argument("--plain", action="store_true", help="line-oriented output for narrow terminals")

    args = parser.parse_args()
    return 1 if args.handler(args) else 0


if __name__ == "__main__":
    sys.exit(main())

"""Read and edit the *-therock-nightly PKGBUILDs.

The PKGBUILDs are the source of truth. Everything here either asks bash what a
PKGBUILD declares or rewrites the few lines that change between nightlies.
"""

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MARKER = "therock-nightly"
# An array with this name lists paths a PKGBUILD leaves to another PKGBUILD
EXCLUDE_ARRAY = "_exclude_files"

# Prints what a PKGBUILD declares, one tab-separated record per line.
_DUMP_SCRIPT = r"""
source ./PKGBUILD
printf 'pkgver\t%s\n' "$pkgver"
printf 'family\t%s\n' "${_amdgpu_family:-}"
printf 'tarball\t%s\n' "${_tarball:-}"
printf 'license_commit\t%s\n' "${_license_commit:-}"
for entry in "${source[@]}"; do printf 'source\t%s\n' "$entry"; done
for name in $(compgen -A arrayvar | grep -E '^_.*files$'); do
    declare -n array=$name
    for item in "${array[@]}"; do printf 'files\t%s\t%s\n' "$name" "$item"; done
done
"""


@dataclass
class Declared:
    """What one PKGBUILD says about itself."""

    directory: Path
    pkgver: str = ""
    family: str = ""
    tarball: str = ""
    license_commit: str = ""
    sources: list[str] = field(default_factory=list)
    # array name -> patterns, e.g. {"_files": [...]} or rocm-llvm's several lists
    file_arrays: dict[str, list[str]] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.directory.name

    @property
    def includes(self) -> list[str]:
        return [p for name, pats in self.file_arrays.items() if name != EXCLUDE_ARRAY for p in pats]

    @property
    def excludes(self) -> list[str]:
        return self.file_arrays.get(EXCLUDE_ARRAY, [])


def pinned_repository(source: str) -> str | None:
    """`owner/repo` for a source entry that fetches a file at a pinned GitHub commit, else None."""
    match = re.search(r"raw\.githubusercontent\.com/([^/]+/[^/]+)/", source)
    return match.group(1) if match else None


def converted_dirs(root: Path = ROOT, only: list[str] | None = None) -> list[Path]:
    """Directories whose PKGBUILD repackages the nightly tarball."""
    dirs = []
    for pkgbuild in sorted(root.glob("*/PKGBUILD")):
        if only and pkgbuild.parent.name not in only:
            continue
        if MARKER in pkgbuild.read_text():
            dirs.append(pkgbuild.parent)
    return dirs


def declared(directory: Path) -> Declared:
    proc = subprocess.run(["bash", "-c", _DUMP_SCRIPT], cwd=directory, capture_output=True, text=True, check=True)
    result = Declared(directory)
    for line in proc.stdout.splitlines():
        key, _tab, value = line.partition("\t")
        if key == "source":
            result.sources.append(value)
        elif key == "files":
            array, _tab, pattern = value.partition("\t")
            result.file_arrays.setdefault(array, []).append(pattern)
        elif key == "pkgver":
            result.pkgver = value
        elif key == "family":
            result.family = value
        elif key == "tarball":
            result.tarball = value
        elif key == "license_commit":
            result.license_commit = value
    return result


def makepkg_config() -> dict[str, Path]:
    """SRCDEST, BUILDDIR and PKGDEST as makepkg itself resolves them."""
    script = ('source /usr/share/makepkg/util/config.sh; load_makepkg_config; '
              'printf "%s\\n" "${SRCDEST:-}" "${BUILDDIR:-}" "${PKGDEST:-}"')
    values = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout.splitlines()
    names = ["SRCDEST", "BUILDDIR", "PKGDEST"]
    return {name: Path(value) for name, value in zip(names, values) if value}


def package_archives(directory: Path) -> list[Path]:
    """Archive paths makepkg produces for this PKGBUILD (several for a split package)."""
    proc = subprocess.run(["makepkg", "--packagelist"], cwd=directory, capture_output=True, text=True, check=True)
    return [Path(line) for line in proc.stdout.split()]


def archive_pkgname(archive: Path) -> str:
    """`rocblas-therock-nightly-10.4.0a20261214-1-x86_64.pkg.tar.zst` -> `rocblas-therock-nightly`."""
    return re.sub(r"-(\d+:)?[^-]+-\d+-(x86_64|any)\.pkg\.tar\.\w+$", "", archive.name)


def printsrcinfo(directory: Path) -> str:
    # NO_COLOR keeps escape codes out of the file
    proc = subprocess.run(["makepkg", "--printsrcinfo"], cwd=directory, capture_output=True, text=True, check=True,
                          env={"PATH": "/usr/bin", "NO_COLOR": "1"})
    if "\x1b" in proc.stdout:
        raise RuntimeError(f"{directory.name}: makepkg --printsrcinfo emitted escape codes")
    return proc.stdout


# ---- editing ----------------------------------------------------------------------

_SUMS_RE = re.compile(r"^(sha256sums|b2sums)=\((.*?)\)", re.MULTILINE | re.DOTALL)


def checksum_algorithm(text: str) -> str:
    match = _SUMS_RE.search(text)
    if not match:
        raise ValueError("no sha256sums or b2sums array")
    return match.group(1)


def checksums(text: str) -> list[str]:
    return re.findall(r"'([0-9a-f]+|SKIP)'", _SUMS_RE.search(text).group(2))


def replace_checksum(text: str, index: int, new: str) -> str:
    """Swap the checksum at `index`, leaving the array's layout alone."""
    array = _SUMS_RE.search(text)
    entries = list(re.finditer(r"'([0-9a-f]+|SKIP)'", array.group(2)))
    start = array.start(2) + entries[index].start(1)
    end = array.start(2) + entries[index].end(1)
    return text[:start] + new + text[end:]


def replace_assignment(text: str, name: str, value: str) -> str:
    """Rewrite a one-line `name=value` assignment; it has to exist exactly once."""
    new_text, count = re.subn(rf"^{re.escape(name)}=.*$", f"{name}={value}", text, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"expected one {name}= line, found {count}")
    return new_text


# ---- journal ------------------------------------------------------------------------


def journal_dir(root: Path = ROOT) -> Path:
    return root / ".nightly" / "journal"


def journal_save(entry: Path, directory: Path) -> None:
    """Keep the files a bump is about to overwrite."""
    target = entry / directory.name
    target.mkdir(parents=True, exist_ok=True)
    for name in ("PKGBUILD", ".SRCINFO"):
        if (directory / name).exists():
            shutil.copy2(directory / name, target / name)


def journal_restore(entry: Path, root: Path = ROOT) -> list[str]:
    restored = []
    for saved in sorted(entry.glob("*/*")):
        shutil.copy2(saved, root / saved.parent.name / saved.name)
        restored.append(f"{saved.parent.name}/{saved.name}")
    return restored

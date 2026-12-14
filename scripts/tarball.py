"""The upstream TheRock SDK tarball: finding, downloading and inspecting it."""

import hashlib
import json
import os
import re
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

INDEX_URL = "https://nightly.repo.amd.com/rocm/core/tarball/"
_VERSION_RE = r"(\d+)\.(\d+)\.(\d+)a(\d{8})"


def tarball_name(family: str, version: str) -> str:
    return f"therock-dist-linux-{family}-{version}.tar.gz"


def available_versions(family: str) -> list[str]:
    """Nightly versions published for a GPU family, oldest first."""
    with urllib.request.urlopen(INDEX_URL, timeout=60) as response:
        index = response.read().decode()
    names = re.findall(rf"therock-dist-linux-{re.escape(family)}-({_VERSION_RE})\.tar\.gz", index)

    # every nightly of a release line shares its x.y.z, so order by that, then by build date
    def key(version: str) -> tuple[int, ...]:
        return tuple(int(part) for part in re.fullmatch(_VERSION_RE, version).groups())

    return sorted({name[0] for name in names}, key=key)


def fetch(family: str, version: str, srcdest: Path) -> Path:
    """Download the tarball into makepkg's SRCDEST unless a complete copy is already there."""
    name = tarball_name(family, version)
    target = srcdest / name
    url = INDEX_URL + name
    request = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(request, timeout=60) as response:
        expected = int(response.headers["Content-Length"])
    if target.exists() and target.stat().st_size == expected:
        return target
    # .part is makepkg's own name for an unfinished download, so either tool can resume it
    partial = target.with_name(name + ".part")
    subprocess.run(["curl", "-fL", "-C", "-", "--retry", "3", "--progress-bar", "-o", str(partial), url], check=True)
    if partial.stat().st_size != expected:
        raise RuntimeError(f"{name}: got {partial.stat().st_size} bytes, the server announced {expected}")
    partial.rename(target)
    return target


def checksums(path: Path) -> dict[str, str]:
    """sha256 and b2 (BLAKE2b-512, what makepkg's b2sums holds) in one read."""
    sha256, blake2 = hashlib.sha256(), hashlib.blake2b()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 22):
            sha256.update(chunk)
            blake2.update(chunk)
    return {"sha256sums": sha256.hexdigest(), "b2sums": blake2.hexdigest()}


def manifest(tarball: Path) -> dict:
    """share/therock/therock_manifest.json: the commits this SDK was built from."""
    # -q stops at the first match instead of decompressing the rest of the archive
    proc = subprocess.run(["bsdtar", "-xOqf", str(tarball), "./share/therock/therock_manifest.json"],
                          capture_output=True, check=True)
    return json.loads(proc.stdout)


def pinned_commits(tarball: Path) -> dict[str, str]:
    """`ROCm/rocm-systems` -> commit, for every repository the manifest pins."""
    pins = {}
    for submodule in manifest(tarball)["submodules"]:
        match = re.search(r"github\.com/([^/]+/[^/]+?)(\.git)?$", submodule["submodule_url"])
        if match:
            pins[match.group(1)] = submodule["pin_sha"]
    return pins


@dataclass(frozen=True)
class Member:
    path: str  # relative to the SDK root, no leading ./
    kind: str  # "dir", "file", "link" or "hardlink"


def listing(tarball: Path, cache_dir: Path | None = None) -> list[Member]:
    """Every archive member. Listing means decompressing 3 GB, so the result is cached."""
    cache = cache_dir / f"{tarball.name}.listing" if cache_dir else None
    if cache and cache.exists() and cache.stat().st_mtime >= tarball.stat().st_mtime:
        lines = cache.read_text().splitlines()
    else:
        proc = subprocess.run(["bsdtar", "-tvf", str(tarball)], capture_output=True, text=True, check=True)
        lines = proc.stdout.splitlines()
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(proc.stdout)
    kinds = {"d": "dir", "-": "file", "l": "link", "h": "hardlink"}
    members = []
    for line in lines:
        # mode links owner group size month day time-or-year name [-> target | link to target]
        name = line.split(None, 8)[8]
        name = re.split(r" -> | link to ", name)[0].removeprefix("./").rstrip("/")
        if name and name != ".":
            members.append(Member(name, kinds.get(line[0], "file")))
    return members


def extract(tarball: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    subprocess.run(["bsdtar", "-xf", str(tarball), "-C", str(destination), "--no-same-owner"], check=True)


def compile_pattern(pattern: str) -> re.Pattern:
    """A bsdtar inclusion pattern as a regex: `*` crosses `/`, and a directory name takes its contents."""
    body = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
    return re.compile(f"^{body}(/.*)?$")


# ---- ELF ------------------------------------------------------------------------------

_DYNAMIC_RE = re.compile(r"\((NEEDED|SONAME|RUNPATH|RPATH)\)\s+.*\[(.*)\]")


def _dynamic_section(path: Path) -> dict | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            if fh.read(4) != b"\x7fELF":
                return None
    except OSError:
        return None
    proc = subprocess.run(["readelf", "-d", str(path)], capture_output=True, text=True)
    info: dict = {"needed": [], "runpath": ""}
    for line in proc.stdout.splitlines():
        match = _DYNAMIC_RE.search(line)
        if not match:
            continue
        tag, value = match.groups()
        if tag == "NEEDED":
            info["needed"].append(value)
        elif tag in ("RUNPATH", "RPATH"):
            info["runpath"] = value
    return info


def elf_scan(tree: Path) -> dict[str, dict]:
    """NEEDED and RUNPATH of every ELF object in an extracted SDK tree."""
    files = [Path(folder) / name for folder, _dirs, names in os.walk(tree) for name in names]
    with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
        results = pool.map(_dynamic_section, files)
    return {str(path.relative_to(tree)): info for path, info in zip(files, results) if info is not None}

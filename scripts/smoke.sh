#!/usr/bin/env bash
# Unpack the built *-therock-nightly packages into a scratch root and run the
# Arch packaging repos' own test.sh scripts against that root instead of /opt/rocm.
# Usage: smoke.sh <pkgbuild-root> <stage-root> <logdir> [dir ...]
set -u

root=$1
stage=$2
logdir=$3
shift 3
mkdir -p "$stage" "$logdir"

if [[ ! -e "$stage/.unpacked" ]]; then
    for pkgbuild in "$root"/*/PKGBUILD; do
        grep -q 'therock-nightly' "$pkgbuild" || continue
        for package in $(cd "$(dirname "$pkgbuild")" && makepkg --packagelist); do
            bsdtar -xf "$package" -C "$stage" --exclude '.BUILDINFO' --exclude '.MTREE' --exclude '.PKGINFO'
        done
    done
    touch "$stage/.unpacked"
fi

rocm="$stage/opt/rocm"
# LD_LIBRARY_PATH outranks ld.so.cache, so nothing falls back to the host's /opt/rocm
clean_env=(env -i "HOME=$HOME" "PATH=$rocm/bin:/usr/bin" "LD_LIBRARY_PATH=$rocm/lib:$rocm/lib/opencl"
           "ROCM_PATH=$rocm" "HIP_PATH=$rocm" "OCL_ICD_VENDORS=$stage/etc/OpenCL/vendors" "CC=gcc")

if (($# > 0)); then
    dirs=("$@")
else
    mapfile -t dirs < <(cd "$root" && for t in */test.sh; do d=$(dirname "$t"); grep -q therock-nightly "$d/PKGBUILD" && echo "$d"; done)
fi

total=${#dirs[@]}
index=0
failed=0
for dir in "${dirs[@]}"; do
    index=$((index + 1))
    work=$(mktemp -d)
    cp "$root/$dir"/test.* "$work/"
    sed -i "s|/opt/rocm|$rocm|g" "$work/test.sh"
    extra_env=()
    # The host's hand-extracted /opt/rocm/lib/libOpenCL.so.1 wins in ld.so.cache and
    # ignores OCL_ICD_VENDORS; pin the system ICD loader the package depends on.
    [[ $dir == rocm-opencl-runtime ]] && extra_env=("LD_PRELOAD=/usr/lib/libOpenCL.so.1")
    if (cd "$work" && "${clean_env[@]}" "${extra_env[@]}" timeout 600 sh -e ./test.sh) >"$logdir/$dir.log" 2>&1; then
        result=OK
    else
        result="FAILED ($?)"
    fi
    printf '[%02d/%02d] %s: %s\n' "$index" "$total" "$dir" "$result"
    [[ $result == OK ]] || failed=$((failed + 1))
done
((failed == 0))

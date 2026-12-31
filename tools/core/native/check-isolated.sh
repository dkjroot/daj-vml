#!/usr/bin/env bash
# Linux acceptance sample. Run with a trusted, locally built kit.
set -euo pipefail
kit=$(realpath "${1:?pass the directory containing daj and stage2.wasm}")
core=$(realpath "$(dirname "$0")/..")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

# Mount just the system libraries used by these binaries. No host /usr,
# interpreter, shell, compiler, solver executable, home or network.
sandbox=(bwrap --unshare-all --die-with-parent --clearenv --proc /proc --dev /dev --tmpfs /tmp)
while read -r lib; do
    case "$lib" in
        */libpython*) echo "Python dependency: $lib" >&2; exit 1 ;;
        /lib/*|/lib64/*|/usr/lib/*) sandbox+=(--ro-bind "$lib" "$lib") ;;
    esac
done < <(ldd "$kit/daj" "$kit/daj-runner.bin" | awk '/=> \// {print $3} /^[[:space:]]*\// {print $1}' | sort -u)

mkdir "$work/next" "$work/app"
cp -a "$kit/." "$work/next/"
rm -- "$work/next/stage2.wasm"
"${sandbox[@]}" --ro-bind "$kit" /kit --ro-bind "$core/selfhost_compiler" /src \
    --bind "$work/next" /next /kit/daj bootstrap /src/sh_vc_smt.daj --out /next/stage2.wasm
cmp "$kit/stage2.wasm" "$work/next/stage2.wasm"

sample="$core/examples/is_even.daj"
"${sandbox[@]}" --ro-bind "$work/next" /kit --ro-bind "$sample" /even.daj \
    --bind "$work/app" /app /kit/daj build /even.daj --entry is_even --exe /app/even

# The last two processes see only the app, Wasmtime and system libraries.
cp -a "$kit/"*wasmtime*.so* "$work/app/"
for pair in "42 true" "43 false"; do
    read -r arg expected <<< "$pair"
    actual=$("${sandbox[@]}" --ro-bind "$work/app" /app /app/even "$arg")
    if [[ "$actual" != "$expected" ]]; then
        echo "even $arg returned $actual, expected $expected" >&2
        exit 1
    fi
done
echo "OK: isolated compiler rebuild, executable build and two application runs"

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

# Check scalar calls, loop induction, array stores, record domains and recursion.
mkdir "$work/examples"
for name in is_even step advance capped fill distance parity snapshot; do
    entry=$name
    if [[ "$name" == parity ]]; then entry=ping; fi
    cp "$core/examples/$name.daj" "$work/examples/"
    "${sandbox[@]}" --ro-bind "$work/next" /kit --ro-bind "$work/examples" /src \
        --bind "$work/app" /app /kit/daj build "/src/$name.daj" --entry "$entry" --exe "/app/$name"
done

# Only the apps, Wasmtime and system libraries are available at runtime.
cp -a "$kit/"*wasmtime*.so* "$work/app/"
run_app() {
    "${sandbox[@]}" --ro-bind "$work/app" /app "/app/$1" "${@:2}"
}
for sample in "is_even 42 true" "is_even 43 false" "step 99 100" "advance 98 100" "advance 130 130" \
              "capped 4294967295 10" "fill 57 57" "parity 99 false" "snapshot 57 57"; do
    read -r name arg expected <<< "$sample"
    actual=$(run_app "$name" "$arg")
    if [[ "$actual" != "$expected" ]]; then
        echo "$name $arg returned $actual, expected $expected" >&2
        exit 1
    fi
done
if [[ $(run_app distance 3 42) != 39 ]]; then
    echo "distance 3 42 should be 39" >&2
    exit 1
fi
if run_app step 100 2>"$work/error" || ! grep -q 'entry precondition failed' "$work/error"; then
    echo "expected step 100 to fail its precondition" >&2
    cat "$work/error" >&2
    exit 1
fi
echo "OK: isolated compiler rebuild, eight executable builds and eleven application runs"

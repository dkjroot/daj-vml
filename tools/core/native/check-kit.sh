#!/usr/bin/env bash
# Run with bash. The applications can also be checked on a second machine.
set -euo pipefail
kit=$(cd "$(dirname "$0")" && pwd)
apps=$kit
if [[ ${1:-} == --apps-only ]]; then
    shift
else
    work=$(mktemp -d "$kit/check-XXXXXXXX")
    apps=$work/apps
    tools=$work/tools
    mkdir "$apps" "$tools"
    cp -a "$kit"/{*.so*,*.bin,daj} "$tools/"
    src=$kit/samples
    compiler=$kit/compiler/sh_vc_smt.daj
    PATH="$kit" "$kit/daj" bootstrap "$compiler" --out "$tools/stage2.wasm"
    dev() { PATH="$tools" "$tools/daj" "$@"; }
    reject() {
        local reason=$1
        shift
        if dev "$@" 2>"$work/error" || ! grep -q "$reason" "$work/error"; then
            cat "$work/error" >&2
            echo "Expected $reason from $*" >&2
            exit 1
        fi
    }
    dev bootstrap "$compiler" --out "$work/next.wasm"
    cmp "$kit/stage2.wasm" "$tools/stage2.wasm"
    cmp "$kit/stage2.wasm" "$work/next.wasm"
    dev fmt "$src/advance.daj" | cmp "$src/advance.daj" -
    dev test "$src/advance.daj"
    dev check "$src/rows.daj"
    dev prove "$src/checked_steps.daj"
    dev prove "$src/parity.daj" --stack-frames 101
    reject STACK prove "$src/parity.daj" --stack-frames 100
    printf 'fn broken(' >"$work/bad.daj"
    reject syntax_err check "$work/bad.daj"
    printf '#%530000s\n' x >"$work/large.daj"
    cat "$src/filled.daj" >>"$work/large.daj"
    test "$(dev run "$work/large.daj" --entry filled 42)" = 42
    dev build "$src/advance.daj" --separate --entry advance --exe "$apps/advance"
    dev build "$src/gcd_u32.daj" --entry gcd_u32 --exe "$apps/gcd"
    dev prove "$src/stdlib/http1_write.daj"
    dev package "$src/http_body.daj" --entry request_body --exe "$apps/http-body"
    dev package "$src/echo.daj" --entry echo --exe "$apps/echo"
    cp -a "$kit/"*wasmtime*.so* "$0" "$apps/"
    if [[ -f "$kit/daj-gpu.bin" ]]; then
        dev kernel "$src/average.daj" --exe "$apps/average"
        cp -a "$kit/"*wgpu_native*.so* "$apps/"
    fi
fi
app() { PATH="$apps" "$apps/$1" "${@:2}"; }
test "$(app advance 98)" = 100
test "$(app gcd 72 24)" = 24
data=$(mktemp -d "$apps/test-XXXXXXXX")
mkdir "$data/input" "$data/output"
printf '\0\1\377' >"$data/input/a"
if app echo --jail-dir "$data" --read input/a --write input/b 2>"$data/error" ||
    ! grep -q 'outside granted' "$data/error"; then
    cat "$data/error" >&2
    exit 1
fi
app echo --jail-dir "$data" --read input/a --write output/b
cmp "$data/input/a" "$data/output/b"
printf 'POST / HTTP/1.1\r\nHost: local\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nHi\r\n0\r\n\r\n' >"$data/input/request"
app http-body --jail-dir "$data" --read input/request --write output/result
test "$(cat "$data/output/result")" = '+Hi'
echo "Passed CPU and file tests in $apps"
if [[ ${1:-} == --gpu ]]; then
    # WSL's GPU driver invokes cat to inspect the host. Keep the rest
    # of the host search path out of the application-only check.
    ln -s "$(command -v cat)" "$data/cat"
    test "$(PATH="$apps:$data" "$apps/average" 4294967295 4294967295 0 3)" = $'4294967295\n1'
    echo "Passed hardware WebGPU and Wasm comparison"
fi

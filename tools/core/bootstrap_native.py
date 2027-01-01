"""One-time bootstrap of the native DAJ host, Wasm compiler and scalar launcher."""

import argparse
import importlib.metadata
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from wasmtime import _ffi
import z3

from compiler_storage import storage_sites
from selfhost_bootstrap import COMPILER_ENTRY_FN, load_selfhost_compiler_bundle

NATIVE = Path(__file__).resolve().with_name("native")
WINDOWS = sys.platform == "win32"
COMMAND = "daj.exe" if WINDOWS else "daj"


def compiler_header(bundle):
    """Generate native ABI metadata from the same verified sources as the seed."""
    from core_ir import array_dim

    cat = bundle.catalogue

    def size(record, field):
        return int(array_dim(dict(bundle.stage2_image.arena.types[record].fields)[field]))

    lines = [
        "namespace daj {",
        f'const string compiler_entry = "{COMPILER_ENTRY_FN}";',
        f'constexpr Word source_capacity = {size("SrcBuf", "data")};',
        f'constexpr Word token_slots = {size("TokStream", "kinds")};',
        f'constexpr Word declaration_slots = {size("ModTable", "d_kinds")};',
        "constexpr struct { const char* name; size_t offset; } errors[] = {",
    ]
    offset = 1
    for v in cat.ctx.adts["ShCompileErr"].variants:
        lines.append(f'    {{"{v.name}", {offset}}},')
        offset += len(v.fields)
    lines += ["};", "constexpr struct { size_t start, stop; Word value, stride; } storage_sites[] = {"]
    base = 0
    for name, _, source in bundle.dag_modules:
        # DAJ offsets are in UTF-8 bytes. Keep comments in the template too.
        text = source.encode().decode("latin1")
        for start, stop, n, stride in storage_sites(name, text):
            lines.append(f"    {{{base + start}, {base + stop}, {n}, {stride}}},")
        base += len(text) + 1
    lines += ["};", "const string compiler_source = [] {", "    string text;"]
    raw = bundle.concatenated_source.encode()
    for pos in range(0, len(raw), 2048):
        chunk = "".join(f"\\x{v:02x}" for v in raw[pos:pos+2048])
        lines.append(f'    text.append("{chunk}");')
    return "\n".join([*lines, "    return text;", "}();", "}", ""])


def msvc_env():
    if shutil.which("cl.exe") and os.environ.get("INCLUDE"):
        return os.environ.copy()
    finder = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    location = subprocess.check_output([
        finder, "-latest", "-products", "*", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
        "-property", "installationPath", "-utf8",
    ], encoding="utf-8").strip()
    if not location:
        raise RuntimeError("Install Visual Studio's Desktop development with C++ workload")
    setup = Path(location) / "VC/Auxiliary/Build/vcvars64.bat"
    result = subprocess.check_output(f'cmd.exe /d /u /c ""{setup}" >nul && set"', encoding="utf-16le")
    return dict(s.split("=", 1) for s in result.splitlines() if "=" in s and not s.startswith("="))


def compile_host(work, dest, wasm, solver, include, with_gpu=False):
    if WINDOWS:
        env = {k.upper(): v for k, v in msvc_env().items()}
        compiler = Path(shutil.which("cl.exe", path=env["PATH"]))

        def import_lib(dll, header, pattern):
            functions = sorted(set(re.findall(pattern, header.read_text(encoding="utf-8"))))
            exports = work / (dll.stem + ".def")
            exports.write_text(f"LIBRARY {dll.name}\nEXPORTS\n" + "\n".join(functions) + "\n", newline="\n")
            lib = exports.with_suffix(".lib")
            subprocess.run([compiler.with_name("lib.exe"), "/nologo", "/machine:x64", f"/def:{exports}", f"/out:{lib}"],
                           check=True, cwd=work, env=env, stdout=subprocess.DEVNULL)
            return lib

        runtime = [import_lib(wasm, NATIVE / "wasm.hpp", r"\bwasm_\w+(?=\()")]
        proofs = [import_lib(solver, NATIVE / "daj.cpp", r"\bZ3_\w+(?=\()")]
        common = [compiler, "/nologo", "/EHsc", "/std:c++17", "/O2", "/MT", "/utf-8",
                  f"/I{work}", f"/I{include}"]
    else:
        env = os.environ.copy()
        common = ["c++", "-std=c++17", "-O2", f"-I{work}", f"-I{include}",
                  f"-L{dest}", "-Wl,-rpath,$ORIGIN"]
        runtime = [f"-l:{wasm.name}"]
        proofs = [f"-l:{solver.name}"]

    targets = [("runner", "daj-runner.bin", runtime), ("daj", COMMAND, runtime + proofs)]
    if with_gpu:
        resources = Path(importlib.metadata.distribution("wgpu").locate_file("wgpu/resources"))
        gpu = resources / ("wgpu_native-release.dll" if WINDOWS else "libwgpu_native-release.so")
        shutil.copy2(gpu, dest)
        if WINDOWS:
            common.append(f"/I{resources}")
            libs = [import_lib(gpu, NATIVE / "gpu_runner.cpp", r"\bwgpu[A-Z]\w+")]
        else:
            common.append(f"-I{resources}")
            libs = [f"-l:{gpu.name}", "-ldl"]
        targets.append(("gpu_runner", "daj-gpu.bin", runtime + libs))
    for name, filename, libs in targets:
        target = dest / filename
        output = [f"/Fe:{target}"] if WINDOWS else ["-o", target]
        subprocess.run([*common, *output, NATIVE / f"{name}.cpp", *libs], cwd=work, env=env, check=True)


def offline_sources(dest, bundle):
    """Include just the DAJ sources used to rebuild and exercise this kit."""
    compiler = dest / "compiler"
    compiler.mkdir()
    for _, path, text in bundle.dag_modules:
        (compiler / path.name).write_text(text, encoding="utf-8", newline="\n")
    samples = dest / "samples"
    samples.mkdir()
    for name in ("step", "advance", "echo", "rows", "filled", "checked_steps", "parity",
                 "snapshot", "guarded_step", "is_even", "capped", "distance", "fill"):
        shutil.copyfile(NATIVE.parent / "examples" / f"{name}.daj", samples / f"{name}.daj")
    for name in ("gcd_u32", "clamp_u32"):
        shutil.copyfile(NATIVE.parent / "stdlib" / f"{name}.daj", samples / f"{name}.daj")
    for name in ("average", "luma", "invert", "savings"):
        shutil.copyfile(NATIVE.parent / "examples/kernels" / f"{name}.daj", samples / f"{name}.daj")
    # Match the project's use stdlib::http1 path inside the offline kit.
    shutil.copyfile(NATIVE.parent / "examples/tools/http_body.daj", samples / "http_body.daj")
    (samples / "stdlib").mkdir()
    for name in ("http1.daj", "http1_write.daj"):
        shutil.copyfile(NATIVE.parent / "stdlib" / name, samples / "stdlib" / name)
    script = "check-kit.ps1" if WINDOWS else "check-kit.sh"
    shutil.copy2(NATIVE / script, dest / script)
    return compiler


def build(dest, *, cache_dir=None, with_gpu=False):
    if sys.platform not in ("win32", "linux") or sys.byteorder != "little":
        raise RuntimeError("Native bootstrap supports Windows x64 and little-endian Linux")
    bundle = load_selfhost_compiler_bundle(cache_dir=cache_dir)
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=False)
    runtime = Path(_ffi.filename)
    z3_dir = Path(z3.__file__).resolve().parent
    solver = z3_dir / "lib" / ("libz3.dll" if WINDOWS else "libz3.so")
    for library in (runtime, solver):
        shutil.copy2(library, dest)
    if WINDOWS:
        for name in ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
            if (solver.parent / name).is_file():
                shutil.copy2(solver.parent / name, dest)
    if not WINDOWS:
        # The dynamic loader uses the SONAME if the wheel defines one.
        for library in (runtime, solver):
            dynamic = subprocess.check_output(["readelf", "-d", library], text=True)
            match = re.search(r"SONAME.*\[(.+?)\]", dynamic)
            if match and match[1] != library.name:
                (dest / match[1]).symlink_to(library.name)
    for package in ["wasmtime", "z3-solver"] + (["wgpu"] if with_gpu else []):
        for file in importlib.metadata.files(package) or []:
            if file.name.lower().startswith("license"):
                shutil.copyfile(file.locate(), dest / f"{package}-LICENSE.txt")
                break
    (dest / "stage2.wasm").write_bytes(bundle.stage2_wasm_bytes)
    with TemporaryDirectory() as temp:
        work = Path(temp)
        (work / "compiler_abi.hpp").write_text(compiler_header(bundle), encoding="utf-8", newline="\n")
        compile_host(work, dest, runtime, solver, z3_dir / "include", with_gpu)
        # Require the new driver to reproduce the verified seed twice before use.
        source = offline_sources(dest, bundle)
        clean = {"PATH": str(dest), **{k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ}}
        rebuilt = work / "rebuilt.wasm"
        subprocess.run([dest / COMMAND, "bootstrap", source / "sh_vc_smt.daj", "--out", rebuilt],
                       check=True, cwd=work, env=clean)
        if rebuilt.read_bytes() != bundle.stage2_wasm_bytes:
            raise RuntimeError("native bootstrap differs from verified seed")
    print(f"Native DAJ driver ready in {dest} (seed {bundle.stage2_sha256})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="fresh output directory")
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--with-gpu", action="store_true", help="include the native WebGPU launcher")
    args = parser.parse_args()
    build(args.out, cache_dir=args.cache_dir, with_gpu=args.with_gpu)

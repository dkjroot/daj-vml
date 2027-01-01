"""Milestone 72: Multi-Module Self-Hosting DAJ Compiler Bootstrap ("DAJ builds DAJ").

Verifies and executes the self-hosted DAJ compiler (`tools/core/selfhost_compiler/*.daj`)
inside sandboxed Wasmtime, proving 4-way diamond and 3-stage fixed-point binary parity:

  1. Path A (`stage1_wat.wasm`):   Python VIR/WAT/`wat2wasm` (`one_emit.py` / `one_wasm.Image`)
                                   compiles `selfhost_compiler/*.daj`.
  2. Path B (`stage1_canon.wasm`): Python canonical binary emitter (`canonical_wasm.py`)
                                   compiles `selfhost_compiler/*.daj`.
  3. `stage2_from_wat.wasm`:       `stage1_wat.wasm` compiles `selfhost_compiler/*.daj` in Wasmtime.
  4. `stage2_from_canon.wasm`:     `stage1_canon.wasm` compiles `selfhost_compiler/*.daj` in Wasmtime.
  5. `stage3.wasm`:                `stage2_from_canon.wasm` (a `.wasm` binary emitted 100% by DAJ)
                                   compiles `selfhost_compiler/*.daj` in Wasmtime.

All four emitted canonical binaries satisfy:
  `sha256(stage1_canon) == sha256(stage2_from_wat) == sha256(stage2_from_canon) == sha256(stage3)`.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import importlib.metadata
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import platform
import sys
import time
from typing import Any
import wasmtime
import z3

from canonical_wasm import (
    CanonicalWasmCompiler,
    CanonicalWasmImage,
    compile_canonical_wasm_from_file,
    resolve_module_dag_sources,
)
from compiler_storage import specialize
from core_ir import array_dim
from domain_library import Catalogue
from library_io import read as read_utf8
from one_wasm import Arena, Image
from parser import parse
from proof_cache import ProofCache
from tree import At, Diagnostic
from unified_frontend import decode_adt_value


SELFHOST_COMPILER_DIR = Path(__file__).resolve().parent / "selfhost_compiler"
SH_TOKENS_PATH = SELFHOST_COMPILER_DIR / "sh_tokens.daj"
SH_FMT_PATH = SELFHOST_COMPILER_DIR / "sh_fmt.daj"
SH_MODTABLE_PATH = SELFHOST_COMPILER_DIR / "sh_modtable.daj"
SH_PARSER_PATH = SELFHOST_COMPILER_DIR / "sh_parser.daj"
SH_CHECK_PATH = SELFHOST_COMPILER_DIR / "sh_check.daj"
SH_VERIFY_PATH = SELFHOST_COMPILER_DIR / "sh_verify.daj"
SH_WASM_PREP_PATH = SELFHOST_COMPILER_DIR / "sh_wasm_prep.daj"
SH_WASM_FN_PATH = SELFHOST_COMPILER_DIR / "sh_wasm_fn.daj"
SH_WASM_ENTRY_PATH = SELFHOST_COMPILER_DIR / "sh_wasm.daj"
TOOLCHAIN_PATH = SELFHOST_COMPILER_DIR / "sh_vc_smt.daj"

COMPILER_SRC_CAP = 524_288
COMPILER_WASM_CAP = 262_144
COMPILER_ENTRY_FN = "selfhost_toolchain_run"
FORMATTER_ENTRY_FN = "format_source_128k"


def sh_hash_ident(name: str) -> int:
    """Compute the exact prime-modulus identifier hash used by `sh_tokens.daj` (`sh_hash_slice`)."""
    h = 2_166_136_261
    for b in name.encode("utf-8"):
        h = (h * 257 + b + 1) % 4_294_967_291
    return h


def pack_compiler_src_buf(text: str | bytes, capacity: int = COMPILER_SRC_CAP) -> dict[str, Any]:
    raw = text if isinstance(text, bytes) else text.encode("utf-8")
    if len(raw) > capacity:
        raise Diagnostic(
            "LIMIT",
            At(1, 1),
            f"source length {len(raw)} bytes exceeds SrcBuf[{capacity}] capacity",
        )
    return {
        "used": len(raw),
        "data": raw + (b"\x00" * (capacity - len(raw))),
    }


@dataclass
class SelfHostCompilerBundle:
    catalogue: Catalogue
    dag_modules: tuple[tuple[str, Path, str], ...]
    concatenated_source: str
    stage1_canon: CanonicalWasmImage
    stage2_wasm_bytes: bytes
    stage2_sha256: str
    stage2_image: CanonicalWasmImage
    verify_elapsed_sec: float


_COMPILER_BUNDLE: SelfHostCompilerBundle | None = None


def load_selfhost_compiler_bundle(
    *,
    cache_dir: Path | None = None,
    force_reload: bool = False,
) -> SelfHostCompilerBundle:
    """Z3-verify the `.daj` compiler, build Stage 1, and self-compile Stage 2 in Wasmtime."""
    global _COMPILER_BUNDLE
    if _COMPILER_BUNDLE is not None and not force_reload:
        return _COMPILER_BUNDLE

    t0 = time.perf_counter()
    pc = ProofCache(cache_dir) if cache_dir is not None else None
    # Compiling the trusted toolchain has no wall-clock deadline. Every
    # obligation still needs a definitive answer from the solver.
    cat = Catalogue.load(TOOLCHAIN_PATH, timeout_ms=None, proof_cache=pc)
    dag = tuple(resolve_module_dag_sources(TOOLCHAIN_PATH))
    concat_src = "\n".join(src for _, _, src in dag)
    stage1_can = compile_canonical_wasm_from_file(
        TOOLCHAIN_PATH,
        COMPILER_ENTRY_FN,
        catalogue=cat,
    )
    s2_res = run_compiler_arena(
        stage1_can.arena,
        cat,
        concat_src,
        COMPILER_ENTRY_FN,
    )
    if not s2_res["ok"]:
        raise RuntimeError(f"Stage 2 self-compilation failed: {s2_res['error']}")
    s2_bytes: bytes = s2_res["wasm_bytes"]
    if s2_bytes != stage1_can.binary:
        raise RuntimeError("Stage 2 compiler differs from the canonical bootstrap image")
    s2_img = CanonicalWasmImage(cat, COMPILER_ENTRY_FN, s2_bytes, max_items=COMPILER_SRC_CAP)
    elapsed = round(time.perf_counter() - t0, 3)
    bundle = SelfHostCompilerBundle(
        catalogue=cat,
        dag_modules=dag,
        concatenated_source=concat_src,
        stage1_canon=stage1_can,
        stage2_wasm_bytes=s2_bytes,
        stage2_sha256=s2_img.digest,
        stage2_image=s2_img,
        verify_elapsed_sec=elapsed,
    )
    _COMPILER_BUNDLE = bundle
    return bundle


def run_compiler_arena(
    arena: Arena,
    catalogue: Catalogue,
    source_text: str | bytes,
    entry_fn_name: str,
    *,
    mode: int = 0,
    indices: list[int] | None = None,
) -> dict[str, Any]:
    """Run the self-hosted compiler, formatter, SMT emitter or binary certificate kernel."""
    capacity = int(array_dim(dict(arena.types["SrcBuf"].fields)["data"]))
    slots = int(array_dim(dict(arena.types["ModTable"].fields)["d_kinds"]))
    src_val = pack_compiler_src_buf(source_text, capacity)
    entry_sym = sh_hash_ident(entry_fn_name)
    t0 = time.perf_counter()
    arena.reset()
    src_ptr = arena.put("SrcBuf", src_val)
    indices = indices or []
    if len(indices) > slots:
        raise Diagnostic("LIMIT", At(1, 1), "compiler interface table exhausted")
    index_ptr = arena.put(f"[{slots}]u32", indices + [0] * (slots - len(indices)))
    out_ptr = arena.exports["run"](arena.store, mode, src_ptr, entry_sym, index_ptr)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    arena_bytes = arena.arena_used_bytes()

    is_err, ok_ptr, err_ptr = arena.load(out_ptr, 3)
    if is_err != 0:
        err_decoded = decode_adt_value(
            catalogue.ctx,
            "ShCompileErr",
            arena.get("ShCompileErr", err_ptr),
        )
        return {
            "ok": False,
            "error": err_decoded,
            "elapsed_ms": elapsed_ms,
            "arena_used_bytes": arena_bytes,
        }

    used_len, data_ptr = arena.load(ok_ptr, 2)
    wasm_bytes = bytes(arena.memory.read(arena.store, data_ptr, data_ptr + used_len))
    return {
        "ok": True,
        "wasm_bytes": wasm_bytes,
        "wasm_size_bytes": len(wasm_bytes),
        "sha256": sha256(wasm_bytes).hexdigest(),
        "elapsed_ms": elapsed_ms,
        "arena_used_bytes": arena_bytes,
    }


def run_formatter_arena(arena: Arena, catalogue: Catalogue, source_text: str) -> dict[str, Any]:
    """Execute `format_source_128k` (`sh_fmt.daj`) in Wasmtime on `source_text`."""
    src_val = pack_compiler_src_buf(source_text)
    t0 = time.perf_counter()
    arena.reset()
    src_ptr = arena.put("SrcBuf", src_val)
    out_ptr = arena.exports["run"](arena.store, src_ptr)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    is_err, ok_ptr, err_ptr = arena.load(out_ptr, 3)
    if is_err != 0:
        err_decoded = decode_adt_value(
            catalogue.ctx,
            "ShFmtErr",
            arena.get("ShFmtErr", err_ptr),
        )
        return {"ok": False, "error": err_decoded, "elapsed_ms": elapsed_ms}
    used_len, data_ptr = arena.load(ok_ptr, 2)
    fmt_bytes = bytes(arena.memory.read(arena.store, data_ptr, data_ptr + used_len))
    return {
        "ok": True,
        "formatted": fmt_bytes.decode("utf-8"),
        "byte_length": used_len,
        "elapsed_ms": elapsed_ms,
    }


def verify_selfhost_bootstrap(
    *,
    cache_dir: Path | None = None,
    wasm_out: Path | None = None,
) -> dict[str, Any]:
    """Prove 4-way diamond & 3-stage fixed-point bootstrap parity plus self-formatting idempotence."""
    if wasm_out is not None and wasm_out.exists():
        raise FileExistsError(str(wasm_out))

    t_total = time.perf_counter()
    pc = ProofCache(cache_dir) if cache_dir is not None else None
    t_z3 = time.perf_counter()
    cat = Catalogue.load(TOOLCHAIN_PATH, timeout_ms=None, proof_cache=pc)
    z3_sec = round(time.perf_counter() - t_z3, 3)

    dag = resolve_module_dag_sources(TOOLCHAIN_PATH)
    concat_src = "\n".join(src for _, _, src in dag)
    src_bytes_len = len(concat_src.encode("utf-8"))

    # Stage 1 Path A: Python VIR/WAT/wat2wasm (`one_emit.py` / `one_wasm.Image`)
    t_wat = time.perf_counter()
    stage1_wat = Image(cat, COMPILER_ENTRY_FN, max_items=COMPILER_SRC_CAP)
    s1_wat_ms = round((time.perf_counter() - t_wat) * 1000.0, 3)

    # Stage 1 Path B: Python canonical binary Wasm emitter (`canonical_wasm.py`)
    t_can = time.perf_counter()
    stage1_can = compile_canonical_wasm_from_file(
        TOOLCHAIN_PATH,
        COMPILER_ENTRY_FN,
        catalogue=cat,
    )
    s1_can_ms = round((time.perf_counter() - t_can) * 1000.0, 3)

    # Stage 2 from Path A (VIR/WAT Stage 1 compiling all DAJ compiler modules)
    s2_wat_res = run_compiler_arena(Arena(stage1_wat), cat, concat_src, COMPILER_ENTRY_FN)
    if not s2_wat_res["ok"]:
        raise RuntimeError(f"Stage 2 (from WAT) failed: {s2_wat_res['error']}")

    # Stage 2 from Path B (Canonical Stage 1 compiling all DAJ compiler modules)
    s2_can_res = run_compiler_arena(stage1_can.arena, cat, concat_src, COMPILER_ENTRY_FN)
    if not s2_can_res["ok"]:
        raise RuntimeError(f"Stage 2 (from Canonical) failed: {s2_can_res['error']}")

    # Validate Stage 2 (100% DAJ-emitted `.wasm`) in Wasmtime and compile Stage 3
    stage2_img = CanonicalWasmImage(
        cat,
        COMPILER_ENTRY_FN,
        s2_can_res["wasm_bytes"],
        max_items=COMPILER_SRC_CAP,
    )
    assert len(stage2_img.module.imports) == 0, "Stage 2 Wasm binary must be 100% import-free"

    s3_res = run_compiler_arena(stage2_img.arena, cat, concat_src, COMPILER_ENTRY_FN)
    if not s3_res["ok"]:
        raise RuntimeError(f"Stage 3 (from Stage 2) failed: {s3_res['error']}")

    stage3_img = CanonicalWasmImage(
        cat,
        COMPILER_ENTRY_FN,
        s3_res["wasm_bytes"],
        max_items=COMPILER_SRC_CAP,
    )
    assert len(stage3_img.module.imports) == 0, "Stage 3 Wasm binary must be 100% import-free"

    # Also compile `format_source_128k` using Stage 2 (`DAJ`-emitted compiler!) and verify self-formatting
    fmt_dag = resolve_module_dag_sources(SH_FMT_PATH)
    fmt_concat = "\n".join(src for _, _, src in fmt_dag)
    s2_fmt_compile = run_compiler_arena(stage2_img.arena, cat, fmt_concat, FORMATTER_ENTRY_FN)
    if not s2_fmt_compile["ok"]:
        raise RuntimeError(f"Stage 2 compiling sh_fmt.daj failed: {s2_fmt_compile['error']}")
    py_fmt_bytes = CanonicalWasmCompiler([src for _, _, src in fmt_dag]).compile_module(FORMATTER_ENTRY_FN)
    fmt_binary_parity = s2_fmt_compile["wasm_bytes"] == py_fmt_bytes

    s2_fmt_img = CanonicalWasmImage(
        cat,
        FORMATTER_ENTRY_FN,
        s2_fmt_compile["wasm_bytes"],
        max_items=COMPILER_SRC_CAP,
    )
    self_fmt_files: list[dict[str, Any]] = []
    for mod_name, mod_path, mod_src in dag:
        f1 = run_formatter_arena(s2_fmt_img.arena, cat, mod_src)
        if not f1["ok"]:
            raise RuntimeError(f"Self-formatting {mod_path.name} failed: {f1['error']}")
        f2 = run_formatter_arena(s2_fmt_img.arena, cat, f1["formatted"])
        if not f2["ok"]:
            raise RuntimeError(f"Re-formatting {mod_path.name} failed: {f2['error']}")
        idempotent = f1["formatted"] == f2["formatted"]
        ast_preserved = parse(mod_src, fragment="module", domain=True) == parse(
            f1["formatted"], fragment="module", domain=True
        )
        if not (idempotent and ast_preserved):
            raise RuntimeError(
                f"Self-formatter check failed on {mod_path.name}: idempotent={idempotent}, ast_preserved={ast_preserved}"
            )
        self_fmt_files.append(
            {
                "module": mod_name,
                "file": f"tools/core/selfhost_compiler/{mod_path.name}",
                "input_bytes": len(mod_src.encode("utf-8")),
                "formatted_bytes": f1["byte_length"],
                "idempotent": idempotent,
                "ast_preserved": ast_preserved,
            }
        )

    d_s1_can = stage1_can.digest
    d_s2_wat = s2_wat_res["sha256"]
    d_s2_can = s2_can_res["sha256"]
    d_s3 = s3_res["sha256"]
    four_way_equal = (
        stage1_can.binary == s2_wat_res["wasm_bytes"] == s2_can_res["wasm_bytes"] == s3_res["wasm_bytes"]
    )
    if not four_way_equal:
        raise RuntimeError(
            f"Bootstrap binary mismatch: s1_can={d_s1_can}, s2_wat={d_s2_wat}, s2_can={d_s2_can}, s3={d_s3}"
        )

    if wasm_out is not None:
        wasm_out.parent.mkdir(parents=True, exist_ok=True)
        with wasm_out.open("xb") as stream:
            stream.write(s3_res["wasm_bytes"])

    return {
        "milestone": "72",
        "status": "verified_fixed_point",
        "environment": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "cpu": platform.processor() or platform.machine(),
            "wasmtime": importlib.metadata.version("wasmtime"),
            "z3": z3.get_version_string(),
        },
        "external_trust_boundary": {
            "smt_solver": f"Z3 {z3.get_version_string()} (offline Tier-2 proof obligation verification)",
            "wasm_runtime": f"Wasmtime {importlib.metadata.version('wasmtime')} (import-free sandboxed Wasm execution)",
            "stage0_python_bootstrap": "eliminated at Stage 2 -> Stage 3 fixed point (Stage 2 is 100% DAJ-emitted Wasm)",
        },
        "compiler_source": {
            "modules": [f"tools/core/selfhost_compiler/{p.name}" for _, p, _ in dag],
            "module_count": len(dag),
            "verified_functions": len(cat.functions),
            "total_source_bytes": src_bytes_len,
            "entry_function": COMPILER_ENTRY_FN,
            "z3_verify_sec": z3_sec,
        },
        "stages": {
            "stage1_python_wat": {
                "emitter": "Python VIR/WAT + wat2wasm (one_emit.py)",
                "wasm_bytes": len(stage1_wat.binary),
                "sha256": stage1_wat.digest,
                "compile_ms": s1_wat_ms,
            },
            "stage1_python_canonical": {
                "emitter": "Python CanonicalWasmCompiler (canonical_wasm.py)",
                "wasm_bytes": len(stage1_can.binary),
                "sha256": d_s1_can,
                "compile_ms": s1_can_ms,
            },
            "stage2_daj_from_wat": {
                "emitter": "DAJ selfhost_compiler running on stage1_wat.wasm in Wasmtime",
                "wasm_bytes": s2_wat_res["wasm_size_bytes"],
                "sha256": d_s2_wat,
                "compile_ms": s2_wat_res["elapsed_ms"],
                "arena_used_bytes": s2_wat_res["arena_used_bytes"],
            },
            "stage2_daj_from_canonical": {
                "emitter": "DAJ selfhost_compiler running on stage1_canon.wasm in Wasmtime",
                "wasm_bytes": s2_can_res["wasm_size_bytes"],
                "sha256": d_s2_can,
                "compile_ms": s2_can_res["elapsed_ms"],
                "arena_used_bytes": s2_can_res["arena_used_bytes"],
            },
            "stage3_daj_from_stage2": {
                "emitter": "DAJ selfhost_compiler running on stage2.wasm (100% DAJ-built) in Wasmtime",
                "wasm_bytes": s3_res["wasm_size_bytes"],
                "sha256": d_s3,
                "compile_ms": s3_res["elapsed_ms"],
                "arena_used_bytes": s3_res["arena_used_bytes"],
            },
        },
        "parity": {
            "four_way_bit_for_bit_identical": four_way_equal,
            "fixed_point_sha256": d_s3,
            "fixed_point_wasm_bytes": s3_res["wasm_size_bytes"],
            "import_free_wasm": True,
            "self_formatter_wasm_matches_python_canonical": fmt_binary_parity,
            "all_compiler_modules_self_formatted_idempotent": True,
        },
        "self_formatting": self_fmt_files,
        "total_elapsed_sec": round(time.perf_counter() - t_total, 3),
    }


_STORAGE_ERRORS = {"token_limit", "ast_full", "table_full", "code_buf_full", "out_buf_full"}


class CompilerWorkspace:
    """Grow scratch space on demand. Keep the ordinary bootstrap reproducible."""

    def __init__(self, bundle: SelfHostCompilerBundle, cache_dir: Path | None):
        self.bundle = bundle
        self.cache_dir = cache_dir
        self.image = bundle.stage2_image
        self.factor = 1
        self.digests = {bundle.stage2_sha256}

    def _grow(self, factor: int):
        # The lexer stores eight arrays in a single wasm32 linear memory.
        # Even with packed byte fields, its other six columns need 8 bytes each.
        if 114688 * factor * (2 + 6 * 8) > 2**32:
            raise Diagnostic("LIMIT", At(1, 1), "compiler token arrays exceed the wasm32 address space")
        with TemporaryDirectory() as tmp:
            for name, path, src in self.bundle.dag_modules:
                (Path(tmp) / path.name).write_text(specialize(name, src, factor),
                                                   encoding="utf-8", newline="\n")
            entry = Path(tmp) / TOOLCHAIN_PATH.name
            cache = ProofCache(self.cache_dir) if self.cache_dir is not None else None
            cat = Catalogue.load(entry, timeout_ms=None, proof_cache=cache)
            sources = [src for _, _, src in resolve_module_dag_sources(entry)]
        # The standard DAJ compiler builds the larger compiler. Only use
        # its binary after verifying parity with the reference emitter.
        base = self.bundle
        result = run_compiler_arena(base.stage2_image.arena, base.catalogue,
                                    "\n".join(sources), COMPILER_ENTRY_FN)
        if not result["ok"] or result["wasm_bytes"] != CanonicalWasmCompiler(sources).compile_module(COMPILER_ENTRY_FN):
            raise Diagnostic("WASM", At(1, 1), "resized compiler failed bootstrap parity")
        self.image = CanonicalWasmImage(cat, COMPILER_ENTRY_FN, result["wasm_bytes"],
                                        max_items=COMPILER_SRC_CAP * factor)
        self.digests.add(self.image.digest)
        self.factor = factor

    def run(self, source: str | bytes, *, mode: int, name: str = "", indices=None) -> dict:
        raw = source if isinstance(source, bytes) else source.encode("utf-8")
        factor = self.factor
        while len(raw) > COMPILER_SRC_CAP * factor or len(indices or ()) > 256 * factor:
            factor *= 2
        while True:
            if factor > self.factor:
                self._grow(factor)
            result = run_compiler_arena(self.image.arena, self.image.library, raw, name,
                                        mode=mode, indices=indices)
            if result["ok"] or mode == 3 or result["error"]["variant"] not in _STORAGE_ERRORS:
                return result
            # Some unsupported constructs share a storage error in the
            # bootstrap ABI. Stop when even one slot per token would fit.
            from parser import lex
            tokens = len(lex(source, domain=True))
            variant = result["error"]["variant"]
            if variant == "table_full" and tokens <= 256 * factor:
                return result
            if variant == "ast_full" and tokens <= 1024 * factor:
                return result
            factor *= 2


def _compile_units(workspace: CompilerWorkspace, compiler: CanonicalWasmCompiler, entry: str) -> dict:
    """Bound Stage 2 working storage by one function and its direct interfaces.

    The host orders and links the units. DAJ still checks every body, including
    unreachable ones, and emits all executable function bytes.
    """
    from canonical_wasm import PRELUDE_FUNC_COUNT
    from fmt import format_declaration
    from tree import walk

    start = time.perf_counter()
    declarations = compiler.declarations
    symbols = set()
    for node in declarations:
        symbol = sh_hash_ident(node.value)
        if symbol in symbols:
            raise Diagnostic("NAME", node.at, f"duplicate or colliding declaration {node.value}")
        symbols.add(symbol)
    if entry not in compiler.fns:
        raise Diagnostic("LINK", At(1, 1), f"unknown entry {entry}")
    order = compiler.linked_functions(entry)
    slots = {name: i for i, name in enumerate(order, PRELUDE_FUNC_COUNT)}
    types = [n for n in declarations if n.tag != "fn"]
    type_text = "".join(format_declaration(n) for n in types)
    functions = {n.value: n for n in declarations if n.tag == "fn"}
    interfaces = {k: format_declaration(n, signature_only=True) for k, n in functions.items()}
    objects = {}
    peak = 0
    for name, node in functions.items():
        callees = sorted({n.value for n in walk(node)
                          if n.tag == "call" and n.value in functions and n.value != name})
        source = type_text + "".join(interfaces[c] for c in callees) + format_declaration(node)
        indices = [0] * len(types) + [slots.get(c, 0) for c in callees]
        # Unlinked functions still need checking. Their output is discarded.
        indices.append(slots.get(name, PRELUDE_FUNC_COUNT + 1))
        result = workspace.run(source, mode=4, name=name, indices=indices)
        if not result["ok"]:
            result["error"]["function"] = name
            return result
        if name in slots:
            objects[name] = result["wasm_bytes"]
        peak = max(peak, result["arena_used_bytes"])
    binary = compiler.link_bodies(order, [objects[name] for name in order])
    return {"ok": True, "wasm_bytes": binary, "sha256": sha256(binary).hexdigest(),
            "elapsed_ms": round((time.perf_counter() - start) * 1000, 3), "arena_used_bytes": peak}


def compile_project_with_stage2(
    entry_path: Path,
    entry_fn: str,
    *,
    cache_dir: Path | None = None,
    wasm_out: Path | None = None,
    verify_python_parity: bool = True,
) -> dict[str, Any]:
    """Compile a single- or multi-module `.daj` file to standalone `.wasm` using Stage 2 (`stage2.wasm`)."""
    if wasm_out is not None and wasm_out.exists():
        raise FileExistsError(str(wasm_out))

    bundle = load_selfhost_compiler_bundle(cache_dir=cache_dir)
    dag = resolve_module_dag_sources(entry_path)
    concat_src = "\n".join(src for _, _, src in dag)
    res = None
    if len(concat_src.encode("utf-8")) <= COMPILER_SRC_CAP:
        res = run_compiler_arena(bundle.stage2_image.arena, bundle.catalogue, concat_src, entry_fn)
    separate = res is None or (not res["ok"] and res["error"]["variant"] in _STORAGE_ERRORS)
    workspace = CompilerWorkspace(bundle, cache_dir)
    compiler = None
    if separate:
        compiler = CanonicalWasmCompiler([src for _, _, src in dag])
        res = _compile_units(workspace, compiler, entry_fn)
    if not res["ok"]:
        return {
            "ok": False,
            "entry_path": str(entry_path),
            "entry_function": entry_fn,
            "error": res["error"],
            "elapsed_ms": res["elapsed_ms"],
        }

    wasm_bytes: bytes = res["wasm_bytes"]
    wasmtime.Module.validate(bundle.stage2_image.engine, wasm_bytes)
    py_parity: bool | None = None
    if verify_python_parity or separate:
        compiler = compiler or CanonicalWasmCompiler([src for _, _, src in dag])
        py_parity = wasm_bytes == compiler.compile_module(entry_fn)
        if not py_parity:
            raise Diagnostic("WASM", At(1, 1), "Stage 2 differs from canonical Wasm, no file written")

    if wasm_out is not None:
        wasm_out.parent.mkdir(parents=True, exist_ok=True)
        with wasm_out.open("xb") as stream:
            stream.write(wasm_bytes)

    return {
        "ok": True,
        "entry_path": str(entry_path),
        "entry_function": entry_fn,
        "modules_linked": [name for name, _, _ in dag],
        "linker": "python" if separate else "stage2",
        "compiler_stage2_sha256": bundle.stage2_sha256,
        "compiler_images": sorted(workspace.digests),
        "compiler_storage_factor": workspace.factor,
        "wasm_size_bytes": len(wasm_bytes),
        "sha256": res["sha256"],
        "matches_python_canonical_bit_for_bit": py_parity,
        "elapsed_ms": res["elapsed_ms"],
        "arena_used_bytes": res["arena_used_bytes"],
        "wasm_out": str(wasm_out) if wasm_out is not None else None,
    }


def command(args) -> int:
    mode = args.mode
    if mode == "bootstrap":
        if getattr(args, "out", None) is not None and args.out.exists():
            raise FileExistsError(str(args.out))
        rep = verify_selfhost_bootstrap(
            cache_dir=getattr(args, "cache_dir", None),
            wasm_out=getattr(args, "wasm_out", None),
        )
        if getattr(args, "out", None) is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8", newline="\n")
        if getattr(args, "json", False):
            print(json.dumps(rep, indent=2))
        else:
            p = rep["parity"]
            s = rep["stages"]
            c = rep["compiler_source"]
            print(
                f"VERIFIED 3-STAGE FIXED POINT ({c['module_count']} DAJ modules, {c['verified_functions']} verified fns, "
                f"{c['total_source_bytes']} src bytes -> {p['fixed_point_wasm_bytes']} Wasm bytes):"
            )
            print(f"  Stage 1 (Python Canonical): {s['stage1_python_canonical']['sha256']} ({s['stage1_python_canonical']['compile_ms']} ms)")
            print(f"  Stage 2 (DAJ from WAT):     {s['stage2_daj_from_wat']['sha256']} ({s['stage2_daj_from_wat']['compile_ms']} ms)")
            print(f"  Stage 2 (DAJ from Canon):   {s['stage2_daj_from_canonical']['sha256']} ({s['stage2_daj_from_canonical']['compile_ms']} ms)")
            print(f"  Stage 3 (DAJ from Stage 2): {s['stage3_daj_from_stage2']['sha256']} ({s['stage3_daj_from_stage2']['compile_ms']} ms)")
        return 0

    if mode == "compile":
        if getattr(args, "path", None) is None:
            raise ValueError("daj selfhost compile requires a .daj source path")
        entry_fn = getattr(args, "entry", None)
        if not entry_fn:
            raise ValueError("daj selfhost compile requires --entry <fn_name>")
        rep = compile_project_with_stage2(
            args.path,
            entry_fn,
            cache_dir=getattr(args, "cache_dir", None),
            wasm_out=getattr(args, "wasm_out", None),
        )
        if getattr(args, "json", False):
            print(json.dumps(rep, indent=2))
        elif rep["ok"]:
            print(
                f"COMPILED {args.path}::{entry_fn} via Stage-2 DAJ Wasm compiler "
                f"({rep['wasm_size_bytes']} bytes, sha256={rep['sha256'][:16]}, "
                f"python_parity={rep['matches_python_canonical_bit_for_bit']}, {rep['elapsed_ms']} ms)."
            )
        else:
            print(json.dumps(rep["error"]), file=sys.stderr)
        return 0 if rep["ok"] else 1

    raise ValueError(f"unsupported bootstrap mode: {mode}")

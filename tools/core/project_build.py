"""Multi-module DAJ project linker and standalone Wasm / ISO C99 builder (`daj build`)."""

from __future__ import annotations

import json
from pathlib import Path
import time

from c_emit import qualify_c_backend
from domain_library import Catalogue
from library_io import distinct, read
from one_wasm import Image
from tree import At, Diagnostic


def _write_fresh(path: Path, content: bytes | str) -> None:
    p = Path(path)
    if p.exists():
        raise FileExistsError(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8") if isinstance(content, str) else content
    p.write_bytes(raw)


def build_project(
    entry_path: Path,
    entry_fn: str,
    *,
    wasm_out: Path | None = None,
    c_out: Path | None = None,
    cache_dir: Path | None = None,
    search_paths=(),
    tier1: bool = False,
    draft: bool = False,
    optimize: bool = False,
    inputs: dict | None = None,
) -> dict:
    """Resolve and verify a multi-module `.daj` DAG and emit standalone Wasm and/or UB-audited C99."""
    t0 = time.perf_counter()
    cat = Catalogue.load(
        entry_path,
        search_paths=tuple(Path(p) for p in search_paths),
        cache_dir=cache_dir,
        tier1=tier1,
        draft=draft,
    )
    if entry_fn not in cat.functions:
        raise Diagnostic("LINK", At(1, 1), f"entry function '{entry_fn}' not found in linked modules {cat.linked_modules}")

    fn_obj = cat.functions[entry_fn]
    report: dict = {
        "status": "built",
        "entry_path": str(Path(entry_path)),
        "entry_function": entry_fn,
        "linked_modules": list(cat.linked_modules),
        "snapshot": cat.snapshot,
        "verification_tier": cat.records[entry_fn].get("verification_tier", "tier2_conformance"),
        "draft": bool(draft),
        "elapsed_ms": 0.0,
    }
    if cat.proof_cache is not None:
        report["cache"] = {
            "hits": cat.proof_cache.hits,
            "misses": cat.proof_cache.misses,
            "invalidations": cat.proof_cache.invalidations,
            "solver_calls": cat.proof_cache.solver_calls,
        }

    image = None
    if wasm_out is not None or inputs is not None:
        if not fn_obj.loan:
            image = Image(cat, entry_fn, keep_checks=draft, optimize=optimize)
        elif wasm_out is not None:
            raise Diagnostic("CAPABILITY", fn_obj.at, f"standalone Wasm export '{entry_fn}' must be pure (use host capability runner for loans)")
    if wasm_out is not None and image is not None:
        _write_fresh(wasm_out, image.binary)
        report["wasm_out"] = str(wasm_out)
        report["wasm_bytes"] = len(image.binary)

    c_qual = None
    if c_out is not None or (inputs is not None and not fn_obj.loan):
        cases = [inputs] if (inputs is not None and not fn_obj.loan) else []
        c_qual = qualify_c_backend("", cases, fn_name=entry_fn, catalogue=cat)
    if c_out is not None and c_qual is not None:
        c_src = c_qual["c_source"]
        _write_fresh(c_out, c_src)
        report["c_out"] = str(c_out)
        report["c_bytes"] = len(c_src.encode("utf-8"))

    if inputs is not None:
        core_ans = cat.run(entry_fn, inputs)
        exec_rep: dict = {"core": cat.decode(entry_fn, core_ans)}
        if image is not None:
            wasm_ans = image.run(inputs)
            if wasm_ans != core_ans:
                raise Diagnostic("WASM", fn_obj.at, f"Wasm disagreed with Core on {entry_fn}")
            exec_rep["wasm"] = cat.decode(entry_fn, wasm_ans)
        if c_qual is not None:
            exec_rep["c99_compared"] = c_qual["compared"]
        report["execution"] = exec_rep

    report["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return report


def command(args) -> int:
    inp = json.loads(read(args.inputs), object_pairs_hook=distinct) if args.inputs else None
    rep = build_project(
        args.path,
        args.entry,
        wasm_out=args.wasm_out,
        c_out=args.c_out,
        cache_dir=args.cache_dir,
        search_paths=tuple(args.search_path or ()),
        tier1=args.tier1,
        draft=args.draft,
        optimize=args.optimize,
        inputs=inp,
    )
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        mods = ", ".join(rep["linked_modules"])
        cache_s = ""
        if "cache" in rep:
            c = rep["cache"]
            cache_s = f" [cache: {c['hits']} hit, {c['misses']} miss]"
        print(f"BUILT {rep['entry_function']} from [{mods}] ({rep['verification_tier']}){cache_s}.")
    return 0

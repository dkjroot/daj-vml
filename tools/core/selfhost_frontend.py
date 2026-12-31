"""Milestone 70: Self-hosted multi-module verified `.daj` front-end (`daj selfhost`).

Compiles and runs the verified 4-module DAJ front-end in sandboxed Wasmtime
using the contiguous packed-byte linear-memory ABI:
  - `selfhost_frontend/tokens.daj`    — lexer, keyword/annotation classifier, line/column tracker
  - `selfhost_frontend/formatter.daj` — canonical 2-space LF formatter with re-lex token preservation proof
  - `selfhost_frontend/ast_ir.daj`    — recursive-descent parser, `AstArena[512]`, declaration content hashers
  - `selfhost_frontend/typecheck.daj` — symbol table (`symmap`), strict no-coercion typechecker, capability
                                        loan & bundle attenuation checker, `@shared`/`@host`/`@device` plane
                                        verifier, recursion `measure` enforcement, and incremental per-declaration
                                        content-hashed recheck engine (`check_daj_incremental`).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import time
from typing import Any
import wasmtime

from c_emit import qualify_c_backend
from domain_library import Catalogue
from fast_check import FastEditSession
from fmt import format_source as format_source_python
from library_io import read as read_utf8
from one_wasm import Arena, Image, TRAPS
from proof_cache import ProofCache
from tree import At, Diagnostic


SELFHOST_DIR = Path(__file__).resolve().parent / "selfhost_frontend"
TOKENS_DAJ_PATH = SELFHOST_DIR / "tokens.daj"
FORMATTER_DAJ_PATH = SELFHOST_DIR / "formatter.daj"
AST_IR_DAJ_PATH = SELFHOST_DIR / "ast_ir.daj"
TYPECHECK_DAJ_PATH = SELFHOST_DIR / "typecheck.daj"

SRC_BUF_CAP = 4096
DECL_BUF_CAP = 32

EMPTY_DECL_SUMMARY: dict[str, int] = {
    "kind": 0,
    "name_sym": 0,
    "iface_hash": 0,
    "body_hash": 0,
    "plane_ann": 0,
    "ann_flags": 0,
    "loan_mode": 0,
    "loan_cap_sym": 0,
    "param_count": 0,
    "p0_sym": 0,
    "p0_ty": 0,
    "p0_tsym": 0,
    "p1_sym": 0,
    "p1_ty": 0,
    "p1_tsym": 0,
    "p2_sym": 0,
    "p2_ty": 0,
    "p2_tsym": 0,
    "ret_ty": 0,
    "ret_tsym": 0,
    "err_tsym": 0,
    "body_ast": 512,
    "line": 1,
}


@dataclass
class SelfHostBundle:
    fmt_catalogue: Catalogue
    fmt_image: Image
    tc_catalogue: Catalogue
    check_full_image: Image
    check_incr_image: Image
    verify_elapsed_sec: float


_PROCESS_BUNDLE: SelfHostBundle | None = None


def load_selfhost_bundle(*, cache_dir: Path | None = None, force_reload: bool = False) -> SelfHostBundle:
    """Verify (or load via `ProofCache`) the 4-module `.daj` front-end and compile Wasmtime images."""
    global _PROCESS_BUNDLE
    if _PROCESS_BUNDLE is not None and not force_reload:
        return _PROCESS_BUNDLE

    t0 = time.perf_counter()
    pc = ProofCache(cache_dir) if cache_dir is not None else None
    fmt_cat = Catalogue.load(FORMATTER_DAJ_PATH, timeout_ms=20000, proof_cache=pc)
    tc_cat = Catalogue.load(TYPECHECK_DAJ_PATH, timeout_ms=20000, proof_cache=pc)
    fmt_img = Image(fmt_cat, "format_daj_source")
    full_img = Image(tc_cat, "check_daj_module")
    incr_img = Image(tc_cat, "check_daj_incremental")
    elapsed = round(time.perf_counter() - t0, 3)
    bundle = SelfHostBundle(
        fmt_catalogue=fmt_cat,
        fmt_image=fmt_img,
        tc_catalogue=tc_cat,
        check_full_image=full_img,
        check_incr_image=incr_img,
        verify_elapsed_sec=elapsed,
    )
    _PROCESS_BUNDLE = bundle
    return bundle


def _pack_src_bytes(text: str) -> tuple[int, bytes]:
    raw = text.encode("utf-8")
    if len(raw) > SRC_BUF_CAP:
        raise Diagnostic(
            "LIMIT",
            At(1, 1),
            f"source length {len(raw)} bytes exceeds Phase-1 SrcBuf[{SRC_BUF_CAP}] capacity",
        )
    padded = raw + (b"\x00" * (SRC_BUF_CAP - len(raw)))
    return len(raw), padded


def _put_packed_srcbuf(arena: Arena, used: int, padded: bytes) -> int:
    data_ptr = arena.put_bytes(padded)
    return arena.words([used, data_ptr])


def _put_compact_declbuf(arena: Arena, active_decls: list[dict[str, int]]) -> int:
    used = len(active_decls)
    empty_ptr = arena.put("DeclSummary", EMPTY_DECL_SUMMARY)
    ptrs = [arena.put("DeclSummary", d) for d in active_decls]
    if used < DECL_BUF_CAP:
        ptrs.extend([empty_ptr] * (DECL_BUF_CAP - used))
    data_ptr = arena.words(ptrs)
    return arena.words([used, data_ptr])


def _read_active_declbuf(arena: Arena, declbuf_ptr: int) -> list[dict[str, int]]:
    used, data_ptr = arena.load(declbuf_ptr, 2)
    if used == 0:
        return []
    elem_ptrs = arena.load(data_ptr, used)
    return [arena.get("DeclSummary", p) for p in elem_ptrs]


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _summarize_ms(samples_ms: list[float]) -> dict[str, float]:
    ordered = sorted(samples_ms)
    return {
        "min_ms": round(ordered[0], 3),
        "p50_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(_percentile(ordered, 95.0), 3),
        "max_ms": round(ordered[-1], 3),
        "mean_ms": round(statistics.fmean(ordered), 3),
    }


class SelfHostedFrontendSession:
    """Reusable sandboxed Wasmtime session for the verified `.daj` formatter & incremental front-end."""

    def __init__(self, *, cache_dir: Path | None = None, bundle: SelfHostBundle | None = None) -> None:
        self.bundle = bundle if bundle is not None else load_selfhost_bundle(cache_dir=cache_dir)
        self._fmt_arena = Arena(self.bundle.fmt_image)
        self._full_arena = Arena(self.bundle.check_full_image)
        self._incr_arena = Arena(self.bundle.check_incr_image)
        self._prev_active_decls: list[dict[str, int]] | None = None
        self._prev_verified: bool = False

    def reset_incremental_state(self) -> None:
        self._prev_active_decls = None
        self._prev_verified = False

    def mark_proofs_discharged(self) -> None:
        """Record that open Z3 proof obligations for the latest checked snapshot have been discharged."""
        if self._prev_active_decls is not None:
            self._prev_verified = True

    def format_source_wasm(self, text: str) -> dict[str, Any]:
        """Format DAJ source in Wasmtime via verified `formatter.daj` (including re-lex token preservation check)."""
        used, padded = _pack_src_bytes(text)
        t0 = time.perf_counter()
        arena = self._fmt_arena
        try:
            arena.reset()
            src_ptr = _put_packed_srcbuf(arena, used, padded)
            out_ptr = arena.exports["run"](arena.store, src_ptr)
            is_err, ok_ptr, err_ptr = arena.load(out_ptr, 3)
            arena_bytes = arena.arena_used_bytes()
            if is_err == 0:
                out_used, out_data_ptr = arena.load(ok_ptr, 2)
                raw_out = bytes(arena.memory.read(arena.store, out_data_ptr, out_data_ptr + out_used))
                formatted = raw_out.decode("utf-8")
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                return {
                    "ok": True,
                    "formatted": formatted,
                    "input_bytes": used,
                    "output_bytes": out_used,
                    "arena_used_bytes": arena_bytes,
                    "elapsed_ms": elapsed_ms,
                }
            err_raw = arena.get("FmtErr", err_ptr)
            decoded = self.bundle.fmt_catalogue.decode(
                "format_daj_source",
                {"is_err": 1, "ok_val": {"used": 0, "data": []}, "err_val": err_raw},
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "ok": False,
                "error": decoded["err"],
                "arena_used_bytes": arena_bytes,
                "elapsed_ms": elapsed_ms,
            }
        except wasmtime.Trap as exc:
            self._fmt_arena = Arena(self.bundle.fmt_image)
            trap_idx = arena.exports["trap"].value(arena.store)
            code = TRAPS[trap_idx] if 0 < trap_idx < len(TRAPS) else "WASM"
            raise Diagnostic(code, At(1, 1), f"self-hosted Wasm formatter trapped ({code})") from exc

    def check_source_wasm(
        self,
        text: str,
        *,
        incremental: bool = True,
        mark_verified_on_initial: bool = False,
    ) -> dict[str, Any]:
        """Run the verified `.daj` parser, symbol table, type/capability/plane checker & incremental diff in Wasmtime."""
        used, padded = _pack_src_bytes(text)
        t0 = time.perf_counter()

        if not incremental or self._prev_active_decls is None:
            arena = self._full_arena
            try:
                arena.reset()
                src_ptr = _put_packed_srcbuf(arena, used, padded)
                out_ptr = arena.exports["run"](arena.store, src_ptr)
                is_err, ok_ptr, err_ptr = arena.load(out_ptr, 3)
                arena_bytes = arena.arena_used_bytes()
                if is_err == 0:
                    decls_ptr, total_decls, fn_count, host_fns, shared_fns, tok_count = arena.load(ok_ptr, 6)
                    active_decls = _read_active_declbuf(arena, decls_ptr)
                    self._prev_active_decls = active_decls
                    self._prev_verified = bool(mark_verified_on_initial)
                    open_cnt = 0 if self._prev_verified else int(fn_count)
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    return {
                        "ok": True,
                        "mode": "full",
                        "status": "verified" if self._prev_verified else "frontend_ok_proofs_open",
                        "verified": self._prev_verified,
                        "total_decls": int(total_decls),
                        "fn_count": int(fn_count),
                        "rechecked_count": int(fn_count),
                        "reused_count": 0,
                        "open_proof_count": open_cnt,
                        "host_fns": int(host_fns),
                        "shared_fns": int(shared_fns),
                        "tok_count": int(tok_count),
                        "arena_used_bytes": arena_bytes,
                        "elapsed_ms": elapsed_ms,
                    }
                err_raw = arena.get("CheckErr", err_ptr)
                decoded = self.bundle.tc_catalogue.decode(
                    "check_daj_module",
                    {"is_err": 1, "ok_val": {}, "err_val": err_raw},
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                return {
                    "ok": False,
                    "mode": "full",
                    "error": decoded["err"],
                    "arena_used_bytes": arena_bytes,
                    "elapsed_ms": elapsed_ms,
                }
            except wasmtime.Trap as exc:
                self._full_arena = Arena(self.bundle.check_full_image)
                trap_idx = arena.exports["trap"].value(arena.store)
                code = TRAPS[trap_idx] if 0 < trap_idx < len(TRAPS) else "WASM"
                raise Diagnostic(code, At(1, 1), f"self-hosted Wasm typechecker trapped ({code})") from exc

        arena = self._incr_arena
        try:
            arena.reset()
            src_ptr = _put_packed_srcbuf(arena, used, padded)
            prev_ptr = _put_compact_declbuf(arena, self._prev_active_decls)
            out_ptr = arena.exports["run"](arena.store, src_ptr, prev_ptr, int(self._prev_verified))
            is_err, ok_ptr, err_ptr = arena.load(out_ptr, 3)
            arena_bytes = arena.arena_used_bytes()
            if is_err == 0:
                (
                    decls_ptr,
                    total_decls,
                    fn_count,
                    rechecked_count,
                    reused_count,
                    open_proof_count,
                    host_fns,
                    shared_fns,
                    all_verified_raw,
                ) = arena.load(ok_ptr, 9)
                active_decls = _read_active_declbuf(arena, decls_ptr)
                all_verified = bool(all_verified_raw)
                self._prev_active_decls = active_decls
                self._prev_verified = all_verified
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                return {
                    "ok": True,
                    "mode": "incremental",
                    "status": "verified" if all_verified else "frontend_ok_proofs_open",
                    "verified": all_verified,
                    "total_decls": int(total_decls),
                    "fn_count": int(fn_count),
                    "rechecked_count": int(rechecked_count),
                    "reused_count": int(reused_count),
                    "open_proof_count": int(open_proof_count),
                    "host_fns": int(host_fns),
                    "shared_fns": int(shared_fns),
                    "arena_used_bytes": arena_bytes,
                    "elapsed_ms": elapsed_ms,
                }
            err_raw = arena.get("CheckErr", err_ptr)
            decoded = self.bundle.tc_catalogue.decode(
                "check_daj_incremental",
                {"is_err": 1, "ok_val": {}, "err_val": err_raw},
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "ok": False,
                "mode": "incremental",
                "error": decoded["err"],
                "arena_used_bytes": arena_bytes,
                "elapsed_ms": elapsed_ms,
            }
        except wasmtime.Trap as exc:
            self._incr_arena = Arena(self.bundle.check_incr_image)
            trap_idx = arena.exports["trap"].value(arena.store)
            code = TRAPS[trap_idx] if 0 < trap_idx < len(TRAPS) else "WASM"
            raise Diagnostic(code, At(1, 1), f"self-hosted Wasm incremental checker trapped ({code})") from exc


BENCH_BASE_MODULE = (
    "# Multi-declaration verified DAJ benchmark module for Wasm vs Python edit-loop trials.\n"
    "type Pct = u8 valid it <= 100\n"
    "type SlotRow = {score: u32, active: bool} valid score <= 10000\n"
    "cap Ledger model rows: [8]SlotRow\n"
    "bundle AppCaps {\n"
    "  ledger: &Ledger\n"
    "}\n"
    "@shared\n"
    "fn clamp_score(x: u32, cap_v: u32) -> r: u32\n"
    "  pre cap_v <= 5000\n"
    "  post r <= cap_v\n"
    "{\n"
    "  if x > cap_v {\n"
    "    cap_v\n"
    "  } else {\n"
    "    x\n"
    "  }\n"
    "}\n"
    "@shared\n"
    "fn bonus_step(base: u32, delta: u32) -> r: u32\n"
    "  pre base <= 2000 and delta <= 500\n"
    "  post r == base + delta\n"
    "{\n"
    "  let total: u32 = base + delta;\n"
    "  total\n"
    "}\n"
    "@host\n"
    "fn countdown_acc(steps: u32, acc: u32) -> r: u32\n"
    "  pre steps <= 16 and acc + steps <= 1000\n"
    "  measure steps\n"
    "  post r == acc + steps\n"
    "{\n"
    "  if steps == 0 {\n"
    "    acc\n"
    "  } else {\n"
    "    countdown_acc(steps - 1, acc + 1)\n"
    "  }\n"
    "}\n"
    "fn apply_update(db: &Ledger, idx: u32, raw_v: u32) -> r: u32\n"
    "  pre idx < 8 and raw_v <= 2000\n"
    "  changes db.rows[idx].score\n"
    "  post r <= 2500\n"
    "{\n"
    "  let boosted: u32 = bonus_step(raw_v, 10);\n"
    "  let bounded: u32 = clamp_score(boosted, 2500);\n"
    "  db.rows[idx].score = bounded;\n"
    "  bounded\n"
    "}\n"
)


def qualify_selfhost_c99_kernels(bundle: SelfHostBundle | None = None) -> dict[str, Any]:
    """Qualify pure self-hosted front-end step kernels through the experimental UB-audited ISO C99 emitter."""
    b = bundle if bundle is not None else load_selfhost_bundle()
    qualify_c_backend(
        "",
        [{"ch": 97}, {"ch": 65}, {"ch": 48}, {"ch": 40}],
        fn_name="char_class",
        catalogue=b.tc_catalogue,
    )
    qualify_c_backend(
        "",
        [{"c0": 45, "c1": 62}, {"c0": 61, "c1": 61}, {"c0": 97, "c1": 98}],
        fn_name="two_char_punct",
        catalogue=b.tc_catalogue,
    )
    qualify_c_backend(
        "",
        [{"k": 24, "kw": 0}, {"k": 33, "kw": 0}, {"k": 3, "kw": 24}],
        fn_name="bin_op_info",
        catalogue=b.tc_catalogue,
    )
    return {
        "qualified_c99_kernels": ["char_class", "two_char_punct", "bin_op_info"],
        "status": "ok",
    }


def benchmark_selfhost_vs_python(*, trials: int = 25, cache_dir: Path | None = None) -> dict[str, Any]:
    """Measure warm p50/p95 edit-loop & formatter latencies: compiled-DAJ Wasmtime vs Python prototype."""
    from tempfile import TemporaryDirectory

    bundle = load_selfhost_bundle(cache_dir=cache_dir)
    wasm_sess = SelfHostedFrontendSession(bundle=bundle)

    with TemporaryDirectory() as tmp_dir:
        eff_py_cache = cache_dir if cache_dir is not None else (Path(tmp_dir) / "py_fast_cache")
        py_sess = FastEditSession(cache_dir=eff_py_cache)
        try:
            init_w = wasm_sess.check_source_wasm(BENCH_BASE_MODULE, incremental=False, mark_verified_on_initial=True)
            assert init_w["ok"] and init_w["verified"], init_w
            init_py, _ = py_sess.check_source(BENCH_BASE_MODULE, module_name="bench_mod", prove=True)
            assert init_py["frontend_ok"] and init_py["verified"], init_py
            _ = wasm_sess.format_source_wasm(BENCH_BASE_MODULE)
            _ = format_source_python(BENCH_BASE_MODULE)

            wasm_samples: dict[str, list[float]] = {
                "noop_edit": [],
                "comment_noop_edit": [],
                "body_edit": [],
                "interface_edit": [],
                "rename_edit": [],
                "format": [],
            }
            py_samples: dict[str, list[float]] = {
                "noop_edit": [],
                "comment_noop_edit": [],
                "body_edit": [],
                "interface_edit": [],
                "rename_edit": [],
                "format": [],
            }
            arena_peaks: dict[str, int] = {}

            # 1. No-op edit (runs full Wasm `check_daj_incremental` kernel with zero Python short-circuiting)
            for _ in range(trials):
                t0 = time.perf_counter()
                rw = wasm_sess.check_source_wasm(BENCH_BASE_MODULE, incremental=True)
                wasm_samples["noop_edit"].append((time.perf_counter() - t0) * 1000.0)
                assert rw["ok"] and rw["rechecked_count"] == 0 and rw["verified"]
                arena_peaks["noop_edit"] = max(arena_peaks.get("noop_edit", 0), rw["arena_used_bytes"])

                t1 = time.perf_counter()
                rp, _ = py_sess.check_source(BENCH_BASE_MODULE, module_name="bench_mod", prove=False)
                py_samples["noop_edit"].append((time.perf_counter() - t1) * 1000.0)
                assert rp["frontend_ok"] and len(rp["rechecked_declarations"]) == 0 and rp["verified"]

            # 2. Comment-only edit (fresh UTF-8 bytes every trial, identical token hashes -> 0 rechecks)
            for idx in range(trials):
                comment_src = BENCH_BASE_MODULE.replace(
                    "# Multi-declaration verified DAJ benchmark module for Wasm vs Python edit-loop trials.",
                    f"# Comment-only edit trial {idx}: zero token or declaration hash changes.",
                )
                t0 = time.perf_counter()
                rw = wasm_sess.check_source_wasm(comment_src, incremental=True)
                wasm_samples["comment_noop_edit"].append((time.perf_counter() - t0) * 1000.0)
                assert rw["ok"] and rw["rechecked_count"] == 0 and rw["verified"]
                arena_peaks["comment_noop_edit"] = max(arena_peaks.get("comment_noop_edit", 0), rw["arena_used_bytes"])

                t1 = time.perf_counter()
                rp, _ = py_sess.check_source(comment_src, module_name="bench_mod", prove=False)
                py_samples["comment_noop_edit"].append((time.perf_counter() - t1) * 1000.0)
                assert rp["frontend_ok"] and len(rp["rechecked_declarations"]) == 0 and rp["verified"]

            # 3. Fresh single-body edit per trial (`apply_update` only -> 1 rechecked, 3 reused, 1 open proof)
            for idx in range(trials):
                _ = wasm_sess.check_source_wasm(BENCH_BASE_MODULE, incremental=False, mark_verified_on_initial=True)
                body_src = BENCH_BASE_MODULE.replace(
                    "let boosted: u32 = bonus_step(raw_v, 10);",
                    f"let boosted: u32 = bonus_step(raw_v, {20 + idx});",
                )
                t0 = time.perf_counter()
                rw = wasm_sess.check_source_wasm(body_src, incremental=True)
                wasm_samples["body_edit"].append((time.perf_counter() - t0) * 1000.0)
                assert (
                    rw["ok"]
                    and rw["rechecked_count"] == 1
                    and rw["reused_count"] == 3
                    and rw["open_proof_count"] == 1
                    and not rw["verified"]
                ), rw
                arena_peaks["body_edit"] = max(arena_peaks.get("body_edit", 0), rw["arena_used_bytes"])

                _ = py_sess.check_source(BENCH_BASE_MODULE, module_name="bench_mod", prove=False)
                t1 = time.perf_counter()
                rp, _ = py_sess.check_source(body_src, module_name="bench_mod", prove=False)
                py_samples["body_edit"].append((time.perf_counter() - t1) * 1000.0)
                assert rp["frontend_ok"] and rp["rechecked_declarations"] == ["apply_update"] and not rp["verified"]

            # 4. Fresh interface edit per trial (`bonus_step` + direct caller `apply_update` -> 2 rechecked, 2 reused)
            for idx in range(trials):
                _ = wasm_sess.check_source_wasm(BENCH_BASE_MODULE, incremental=False, mark_verified_on_initial=True)
                iface_src = BENCH_BASE_MODULE.replace(
                    "pre base <= 2000 and delta <= 500",
                    f"pre base <= {2100 + idx} and delta <= 500",
                )
                t0 = time.perf_counter()
                rw = wasm_sess.check_source_wasm(iface_src, incremental=True)
                wasm_samples["interface_edit"].append((time.perf_counter() - t0) * 1000.0)
                assert rw["ok"] and rw["rechecked_count"] == 2 and rw["reused_count"] == 2 and not rw["verified"], rw
                arena_peaks["interface_edit"] = max(arena_peaks.get("interface_edit", 0), rw["arena_used_bytes"])

                _ = py_sess.check_source(BENCH_BASE_MODULE, module_name="bench_mod", prove=False)
                t1 = time.perf_counter()
                rp, _ = py_sess.check_source(iface_src, module_name="bench_mod", prove=False)
                py_samples["interface_edit"].append((time.perf_counter() - t1) * 1000.0)
                assert rp["frontend_ok"] and sorted(rp["rechecked_declarations"]) == ["apply_update", "bonus_step"]

            # 5. Fresh rename edit per trial (`bonus_step` -> `bonus_step_r{idx}` + callsite in `apply_update`)
            for idx in range(trials):
                _ = wasm_sess.check_source_wasm(BENCH_BASE_MODULE, incremental=False, mark_verified_on_initial=True)
                rename_src = BENCH_BASE_MODULE.replace("bonus_step", f"bonus_step_r{idx}")
                t0 = time.perf_counter()
                rw = wasm_sess.check_source_wasm(rename_src, incremental=True)
                wasm_samples["rename_edit"].append((time.perf_counter() - t0) * 1000.0)
                assert rw["ok"] and rw["rechecked_count"] == 2 and rw["reused_count"] == 2 and not rw["verified"], rw
                arena_peaks["rename_edit"] = max(arena_peaks.get("rename_edit", 0), rw["arena_used_bytes"])

                _ = py_sess.check_source(BENCH_BASE_MODULE, module_name="bench_mod", prove=False)
                t1 = time.perf_counter()
                rp, _ = py_sess.check_source(rename_src, module_name="bench_mod", prove=False)
                py_samples["rename_edit"].append((time.perf_counter() - t1) * 1000.0)
                assert rp["frontend_ok"] and len(rp["rechecked_declarations"]) == 2

            # 6. Canonical formatting + re-lex token preservation
            for _ in range(trials):
                t0 = time.perf_counter()
                fw = wasm_sess.format_source_wasm(BENCH_BASE_MODULE)
                wasm_samples["format"].append((time.perf_counter() - t0) * 1000.0)
                assert fw["ok"], fw
                arena_peaks["format"] = max(arena_peaks.get("format", 0), fw["arena_used_bytes"])

                t1 = time.perf_counter()
                _ = format_source_python(BENCH_BASE_MODULE)
                py_samples["format"].append((time.perf_counter() - t1) * 1000.0)

            comparisons: dict[str, Any] = {}
            for key in ("noop_edit", "comment_noop_edit", "body_edit", "interface_edit", "rename_edit", "format"):
                w_stat = _summarize_ms(wasm_samples[key])
                p_stat = _summarize_ms(py_samples[key])
                speedup = round(p_stat["p50_ms"] / max(w_stat["p50_ms"], 0.001), 2)
                comparisons[key] = {
                    "compiled_daj_wasm": w_stat,
                    "python_prototype": p_stat,
                    "wasm_arena_used_bytes": arena_peaks[key],
                    "wasm_speedup_vs_python_p50x": speedup,
                }

            c99_rep = qualify_selfhost_c99_kernels(bundle)
            noop_p95 = comparisons["noop_edit"]["compiled_daj_wasm"]["p95_ms"]
            comment_p95 = comparisons["comment_noop_edit"]["compiled_daj_wasm"]["p95_ms"]
            body_p95 = comparisons["body_edit"]["compiled_daj_wasm"]["p95_ms"]

            import importlib.metadata

            return {
                "milestone": "70",
                "environment": {
                    "os": platform.platform(),
                    "python": platform.python_version(),
                    "cpu": platform.processor() or platform.machine(),
                    "wasmtime": importlib.metadata.version("wasmtime"),
                    "trials": trials,
                },
                "modules_verified": [
                    "tools/core/selfhost_frontend/tokens.daj",
                    "tools/core/selfhost_frontend/formatter.daj",
                    "tools/core/selfhost_frontend/ast_ir.daj",
                    "tools/core/selfhost_frontend/typecheck.daj",
                ],
                "linked_verified_functions": len(bundle.tc_catalogue.functions),
                "wasm_binary_bytes": {
                    "format_daj_source": len(bundle.fmt_image.binary),
                    "check_daj_module": len(bundle.check_full_image.binary),
                    "check_daj_incremental": len(bundle.check_incr_image.binary),
                },
                "experimental_c99_qualification": c99_rep,
                "targets_language_md_sec2": {
                    "noop_target_ms": 5.0,
                    "body_edit_p95_target_ms": 20.0,
                    "compiled_daj_wasm_noop_p95_ms": noop_p95,
                    "compiled_daj_wasm_comment_noop_p95_ms": comment_p95,
                    "compiled_daj_wasm_body_edit_p95_ms": body_p95,
                    "meets_noop_target": noop_p95 <= 5.0 and comment_p95 <= 5.0,
                    "meets_body_edit_target": body_p95 <= 20.0,
                },
                "workloads": comparisons,
            }
        finally:
            py_sess.close()


def command(args) -> int:
    mode = args.mode
    if mode in {"smt", "check-cert"}:
        from selfhost_proofs import command as proof_command
        return proof_command(args)
    if mode in {"bootstrap", "compile"}:
        from selfhost_bootstrap import command as bootstrap_command
        return bootstrap_command(args)
    if mode == "bench":
        if getattr(args, "out", None) is not None and args.out.exists():
            raise FileExistsError(str(args.out))
        rep = benchmark_selfhost_vs_python(trials=args.trials, cache_dir=args.cache_dir)
        if getattr(args, "out", None) is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8", newline="\n")
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            t = rep["targets_language_md_sec2"]
            w = rep["workloads"]
            print(
                f"Self-hosted DAJ Wasm front-end ({rep['linked_verified_functions']} verified fns): "
                f"noop p50={w['noop_edit']['compiled_daj_wasm']['p50_ms']}ms p95={t['compiled_daj_wasm_noop_p95_ms']}ms | "
                f"body p50={w['body_edit']['compiled_daj_wasm']['p50_ms']}ms p95={t['compiled_daj_wasm_body_edit_p95_ms']}ms | "
                f"iface p50={w['interface_edit']['compiled_daj_wasm']['p50_ms']}ms | "
                f"fmt p50={w['format']['compiled_daj_wasm']['p50_ms']}ms"
            )
            print(
                f"Python prototype baseline: "
                f"noop p50={w['noop_edit']['python_prototype']['p50_ms']}ms | "
                f"body p50={w['body_edit']['python_prototype']['p50_ms']}ms | "
                f"iface p50={w['interface_edit']['python_prototype']['p50_ms']}ms | "
                f"fmt p50={w['format']['python_prototype']['p50_ms']}ms"
            )
        return 0

    if getattr(args, "path", None) is None:
        raise ValueError(f"daj selfhost {mode} requires a source file path")

    src_text = read_utf8(args.path)
    large = len(src_text.encode("utf-8")) > SRC_BUF_CAP

    # The incremental compiler is a small fast path. Its scratch space
    # and u32-only scanner must not constrain the full compiler.
    if not large and mode in {"fmt", "check"}:
        if mode == "check" and any(line.lstrip().startswith(("use ", "buf ", "opaque type ", "refine "))
                                   for line in src_text.splitlines()):
            large = True
        else:
            sess = SelfHostedFrontendSession(cache_dir=args.cache_dir)
            res = (sess.format_source_wasm(src_text) if mode == "fmt" else
                   sess.check_source_wasm(src_text, incremental=not getattr(args, "no_incremental", False)))
            large = not res["ok"] and res["error"]["variant"] in {
                "num_overflow", "token_limit", "nest_limit", "ast_full", "decl_limit", "scope_full", "out_buf_full",
            }

    if mode == "fmt":
        if large:
            from selfhost_bootstrap import CompilerWorkspace, load_selfhost_compiler_bundle
            bundle = load_selfhost_compiler_bundle(cache_dir=args.cache_dir)
            res = CompilerWorkspace(bundle, args.cache_dir).run(src_text, mode=1)
            if res["ok"]:
                formatted = res.pop("wasm_bytes").decode("utf-8")
                from parser import parse
                if parse(formatted, domain=True) != parse(src_text, domain=True):
                    raise Diagnostic("FORMAT", At(1, 1), "Stage 2 formatting changed the syntax tree")
                res = {"ok": True, "formatted": formatted, "elapsed_ms": res["elapsed_ms"]}
        if not res["ok"]:
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(json.dumps(res["error"]), file=sys.stderr)
            return 1
        formatted = res["formatted"]
        if getattr(args, "check", False):
            if formatted != src_text:
                if args.json:
                    print(json.dumps({**res, "canonical": False}, indent=2))
                else:
                    print(f"{args.path} is not in canonical self-hosted format.", file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps({**res, "canonical": True}, indent=2))
            return 0
        if getattr(args, "write", False):
            if formatted != src_text:
                args.path.write_text(formatted, encoding="utf-8", newline="\n")
            if args.json:
                print(json.dumps({**res, "written": True}, indent=2))
            return 0
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            sys.stdout.write(formatted)
        return 0

    if mode == "check":
        if large:
            from canonical_wasm import CanonicalWasmCompiler, resolve_module_dag_sources
            from selfhost_bootstrap import compile_project_with_stage2
            dag = resolve_module_dag_sources(args.path)
            compiler = CanonicalWasmCompiler([src for _, _, src in dag])
            if not compiler.fns:
                raise Diagnostic("UNSUPPORTED", At(1, 1), "Stage 2 checking needs a function")
            res = compile_project_with_stage2(args.path, next(iter(compiler.fns)), cache_dir=args.cache_dir)
            if res["ok"]:
                count = len(compiler.fns)
                res.update(mode="full", status="frontend_ok_proofs_open", verified=False,
                           total_decls=len(compiler.declarations), fn_count=count,
                           rechecked_count=count, reused_count=0, open_proof_count=count)
        if args.json:
            print(json.dumps(res, indent=2))
        elif res["ok"]:
            print(
                f"{res['status'].upper()} via compiled-DAJ Wasm ({res['rechecked_count']} rechecked, "
                f"{res['reused_count']} reused, {res['open_proof_count']} open proof(s), "
                f"{res['elapsed_ms']} ms, {res['arena_used_bytes']} arena bytes)."
            )
        else:
            print(json.dumps(res["error"]), file=sys.stderr)
        return 0 if res["ok"] else 1

    raise ValueError(f"unknown selfhost mode: {mode}")

"""Deepened DAJ-in-DAJ Self-Hosting & Verified Farkas Proof Certificate TCB Kernel (`daj tcb-check`).

Implements Milestone 56 (Option 4 — `vision/vision.md` "DAJ builds DAJ" & `vision/language.md` §14):
  1. Whole-Buffer DAJ-in-DAJ Block Compiler (`tools/core/tcb_kernel/self_compiler.daj`):
     Moves lexing, identifier symbol hashing, `let` local symbol-table binding,
     `if / else` structured Wasm control flow (`0x04 0x7f ... 0x05 ... 0x0b`),
     iterative shunting-yard precedence parsing, strict no-coercion `u32`/`bool`
     typechecking, AND complete WebAssembly binary section assembly (`\\0asm\\1\\0\\0\\0`
     Type/Func/Export/Code sections) 100% into Z3-verified DAJ!
  2. Z3-Verified DAJ-in-DAJ Farkas Certificate Kernel (`tools/core/tcb_kernel/farkas_kernel.daj`):
     Cross-checks every Farkas linear-inequality refutation witness in `.dajcert`
     inside standalone `daj.one` WebAssembly (and UB-audited ISO C99) using exact
     overflow-checked 128-bit-style `(pos_sum: u64, neg_sum: u64)` arithmetic.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

import wasmtime

from c_emit import qualify_c_backend
from cert_checker import (
    CertError,
    LinExpr,
    check_certificate,
    extract_obligations,
    f_not,
    flatten_refutation_facts,
    formula_from_json,
    parse_types_and_function,
)
from certificates import generate_certificate
from domain_library import Catalogue
from domain_run import Machine
from fmt import format_source
from one_wasm import Image


HERE = Path(__file__).resolve().parent
TCB_DIR = HERE / "tcb_kernel"
SELF_COMPILER_DAJ = TCB_DIR / "self_compiler.daj"
FARKAS_KERNEL_DAJ = TCB_DIR / "farkas_kernel.daj"
IO_BUF_LEN = 640

_COMPILER_CAT: Catalogue | None = None
_COMPILER_WASM: dict[str, Image] = {}
_FARKAS_CAT: Catalogue | None = None
_FARKAS_WASM: dict[str, Image] = {}


def load_self_compiler(*, force_reload: bool = False) -> Catalogue:
    global _COMPILER_CAT, _COMPILER_WASM
    if _COMPILER_CAT is None or force_reload:
        _COMPILER_CAT = Catalogue.load(SELF_COMPILER_DAJ, timeout_ms=20000)
        _COMPILER_WASM = {
            "scan_ident_symbol": Image(_COMPILER_CAT, "scan_ident_symbol"),
            "compile_daj_block_to_wasm": Image(_COMPILER_CAT, "compile_daj_block_to_wasm"),
        }
    return _COMPILER_CAT


def load_farkas_kernel(*, force_reload: bool = False) -> Catalogue:
    global _FARKAS_CAT, _FARKAS_WASM
    if _FARKAS_CAT is None or force_reload:
        _FARKAS_CAT = Catalogue.load(FARKAS_KERNEL_DAJ, timeout_ms=10000)
        _FARKAS_WASM = {
            "farkas_accum_step": Image(_FARKAS_CAT, "farkas_accum_step"),
            "verify_farkas_var_cancel": Image(_FARKAS_CAT, "verify_farkas_var_cancel"),
            "verify_farkas_const_contradiction": Image(_FARKAS_CAT, "verify_farkas_const_contradiction"),
        }
    return _FARKAS_CAT


class SelfCompileFailure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SelfHostedBlockArtifact:
    block_source: str
    params: tuple[tuple[str, str], ...]
    result_type: str
    let_locals_count: int
    wasm_bytes: bytes
    wasm_sha256: str
    stage_mode: str

    def run(self, inputs: dict[str, Any]) -> int | bool:
        engine = wasmtime.Engine()
        wasmtime.Module.validate(engine, self.wasm_bytes)
        mod = wasmtime.Module(engine, self.wasm_bytes)
        store = wasmtime.Store(engine)
        inst = wasmtime.Instance(store, mod, [])
        fn = inst.exports(store)["eval"]
        raw_args = []
        for pname, pty in self.params:
            val = inputs[pname]
            raw_args.append(int(bool(val)) if pty == "bool" else int(val))
        out = fn(store, *raw_args)
        if self.result_type == "bool":
            return bool(out & 1)
        return out & 0xFFFFFFFF


def _call_compiler_fn(stage_mode: str, fn_name: str, inputs: dict[str, Any]) -> Any:
    cat = load_self_compiler()
    if stage_mode == "wasm":
        return _COMPILER_WASM[fn_name].run(inputs)
    if stage_mode == "core":
        return Machine(cat.types, cat.functions, fuel=1_500_000).run(cat.functions[fn_name], inputs)
    raise ValueError(f"Unsupported stage_mode {stage_mode!r}")


def compile_block_in_daj(
    block_source: str,
    params: list[tuple[str, str]],
    *,
    stage_mode: str = "wasm",
) -> SelfHostedBlockArtifact:
    """Compile a DAJ block (`let` bindings, `if`/`else`, expressions) 100% inside verified DAJ."""
    if len(params) > 4:
        raise SelfCompileFailure("E-SELF-PARAMS", "self-hosted block profile supports up to 4 parameters")
    seen_names: set[str] = set()
    sym_ids = [0, 0, 0, 0]
    ty_codes = [0, 0, 0, 0]

    for idx, (pname, pty) in enumerate(params):
        if pty not in {"u32", "bool"}:
            raise SelfCompileFailure("E-SELF-PARAM-TYPE", f"expected u32 or bool parameter, got {pty!r}")
        if pname in seen_names:
            raise SelfCompileFailure("E-SELF-DUP-PARAM", f"duplicate parameter {pname!r}")
        seen_names.add(pname)
        pbytes = list(pname.encode("utf-8"))
        if not pbytes or len(pbytes) > IO_BUF_LEN:
            raise SelfCompileFailure("E-SELF-PARAM-NAME", f"invalid parameter name {pname!r}")
        padded_name = pbytes + [0] * (IO_BUF_LEN - len(pbytes))
        sym_res = _call_compiler_fn(stage_mode, "scan_ident_symbol", {"src": padded_name, "limit": len(pbytes)})
        if "err" in sym_res:
            raise SelfCompileFailure(f"E-SELF-{sym_res['err'].upper()}", f"invalid identifier {pname!r}")
        sym_ids[idx] = int(sym_res["ok"])
        ty_codes[idx] = 1 if pty == "bool" else 0

    src_bytes = list(block_source.encode("utf-8"))
    if len(src_bytes) > IO_BUF_LEN:
        raise SelfCompileFailure("E-SELF-LENGTH", f"block source exceeds {IO_BUF_LEN} bytes")
    padded_src = src_bytes + [0] * (IO_BUF_LEN - len(src_bytes))

    param_sig = {
        "count": len(params),
        "s0": sym_ids[0],
        "t0": ty_codes[0],
        "s1": sym_ids[1],
        "t1": ty_codes[1],
        "s2": sym_ids[2],
        "t2": ty_codes[2],
        "s3": sym_ids[3],
        "t3": ty_codes[3],
    }
    comp_res = _call_compiler_fn(
        stage_mode,
        "compile_daj_block_to_wasm",
        {"src": padded_src, "src_len": len(src_bytes), "params": param_sig},
    )
    if "err" in comp_res:
        err_tag = comp_res["err"]
        raise SelfCompileFailure(f"E-SELF-{err_tag.upper()}", f"DAJ self-compiler rejected block: {err_tag}")

    out_buf = comp_res["ok"]
    wasm_len = int(out_buf[0]) + int(out_buf[1]) * 256
    res_ty = "bool" if int(out_buf[2]) == 1 else "u32"
    let_count = int(out_buf[3])
    wasm_bytes = bytes(out_buf[4 : 4 + wasm_len])

    engine = wasmtime.Engine()
    wasmtime.Module.validate(engine, wasm_bytes)

    return SelfHostedBlockArtifact(
        block_source=block_source,
        params=tuple(params),
        result_type=res_ty,
        let_locals_count=let_count,
        wasm_bytes=wasm_bytes,
        wasm_sha256=hashlib.sha256(wasm_bytes).hexdigest(),
        stage_mode=stage_mode,
    )


def qualify_self_compiler_c99() -> dict[str, Any]:
    """Qualify the self-hosted compiler's record-valued step kernels through UB-audited ISO C99."""
    cat = load_self_compiler()
    c_uleb = qualify_c_backend("", [{"x": 300}], fn_name="encode_uleb_u16", catalogue=cat)
    c_const = qualify_c_backend("", [{"x": 65537}], fn_name="encode_i32_const_instr", catalogue=cat)
    c_binop = qualify_c_backend("", [{"tk": 9, "lhs_ty": 0, "rhs_ty": 0}], fn_name="check_and_encode_binop", catalogue=cat)
    return {
        "encode_uleb_u16": c_uleb["audit"],
        "encode_i32_const_instr": c_const["audit"],
        "check_and_encode_binop": c_binop["audit"],
        "all_ub_free": all(
            rep["audit"]["zero_dynamic_malloc"] and rep["audit"]["zero_signed_overflow_ub"]
            for rep in (c_uleb, c_const, c_binop)
        ),
    }


def verify_block_fixed_point(
    block_source: str,
    params: list[tuple[str, str]],
    cases: list[dict[str, Any]],
) -> dict[str, Any]:
    """Prove Stage-1 (Core DAJ) == Stage-2 (Wasm DAJ) byte identity + Reference DAJ Wasm parity."""
    art_core = compile_block_in_daj(block_source, params, stage_mode="core")
    art_wasm = compile_block_in_daj(block_source, params, stage_mode="wasm")
    if art_core.wasm_bytes != art_wasm.wasm_bytes:
        raise AssertionError("Stage-1 Core and Stage-2 Wasm self-hosted compilers emitted different Wasm bytes!")

    param_sig = ", ".join(f"{name}: {ty}" for name, ty in params)
    # Build reference DAJ function (using draft=True so arbitrary user u32 arithmetic/divisions match Wasm semantics)
    if "=>" in block_source and "let " not in block_source and "if " not in block_source:
        from core_check import validate
        from domain_core import Checker
        from parser import parse
        spec_src = f"fn ref_block({param_sig}) -> r: bool\n  post {block_source}\n"
        fn_spec = Checker({}, {}).function(parse(spec_src, domain=True).children[0])
        validate(fn_spec, {}, {}, declaration=True)
        machine = Machine({}, {})
        run_ref = lambda inp: machine.eval(fn_spec.post[0], {**inp, "r": True}, logic=True)
    else:
        raw_lines = block_source.strip().splitlines()
        if "=>" in raw_lines[-1]:
            lhs_imp, rhs_imp = raw_lines[-1].split("=>", 1)
            raw_lines[-1] = f"(not ({lhs_imp.strip()})) or ({rhs_imp.strip()})"
        indented = "\n".join("  " + ln for ln in raw_lines)
        ref_mod_src = format_source(
            f"fn ref_block({param_sig}) -> r: {art_wasm.result_type}\n"
            f"  post true\n"
            f"{{\n"
            f"{indented}\n"
            f"}}\n"
        )
        ref_cat = Catalogue.from_module(ref_mod_src, draft=True)
        ref_img = Image(ref_cat, "ref_block")
        run_ref = lambda inp: ref_img.run(inp)

    case_results = []
    for inp in cases:
        self_val = art_wasm.run(inp)
        ref_val = run_ref(inp)
        if self_val != ref_val:
            raise AssertionError(f"Self-hosted Wasm output {self_val} != Reference DAJ output {ref_val} on {inp}")
        case_results.append({"inputs": inp, "result": self_val})

    c99_qual = qualify_self_compiler_c99()
    return {
        "status": "self_hosted_block_fixed_point_verified",
        "result_type": art_wasm.result_type,
        "let_locals_count": art_wasm.let_locals_count,
        "wasm_size_bytes": len(art_wasm.wasm_bytes),
        "stage1_sha256": art_core.wasm_sha256,
        "stage2_sha256": art_wasm.wasm_sha256,
        "byte_identical": True,
        "c99_step_kernels_qualified": c99_qual["all_ub_free"],
        "cases_verified": len(case_results),
        "outputs": case_results,
    }


def _split_signed_u64(vals: list[int]) -> tuple[list[int], list[int]]:
    mags: list[int] = []
    negs: list[int] = []
    for v in vals:
        mag = abs(int(v))
        if mag > 0xFFFFFFFFFFFFFFFF:
            raise CertError("E-CERT-FARKAS", "Farkas coefficient magnitude exceeds u64")
        mags.append(mag)
        negs.append(1 if v < 0 else 0)
    return mags, negs


def _verify_farkas_nodes_in_daj_wasm(facts: list[tuple], node: dict) -> tuple[int, int]:
    """Recursively verify every `farkas` node in a proof tree via compiled DAJ Wasm + Core."""
    fcat = load_farkas_kernel()
    wasm_cancel = _FARKAS_WASM["verify_farkas_var_cancel"]
    wasm_const = _FARKAS_WASM["verify_farkas_const_contradiction"]
    machine = Machine(fcat.types, fcat.functions, fuel=500_000)

    flat = flatten_refutation_facts(facts)
    rule = node.get("rule")

    if rule == "contradiction":
        return 0, 0

    if rule == "farkas":
        terms = node.get("terms")
        if not isinstance(terms, list) or not terms:
            raise CertError("E-CERT-FARKAS", "empty farkas terms")
        weights: list[int] = []
        selected_lins: list[LinExpr] = []
        var_names: set[str] = set()
        for item in terms:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or not isinstance(item[0], int)
                or isinstance(item[0], bool)
                or not isinstance(item[1], int)
                or isinstance(item[1], bool)
            ):
                raise CertError("E-CERT-FARKAS", "malformed farkas term")
            f_idx, w = item
            if w < 0 or w > 0xFFFFFFFFFFFFFFFF:
                raise CertError("E-CERT-FARKAS", f"invalid farkas multiplier {w}")
            if not (0 <= f_idx < len(flat)) or flat[f_idx][0] != "le":
                raise CertError("E-CERT-FARKAS", f"invalid linear inequality index {f_idx}")
            lin: LinExpr = flat[f_idx][1]
            weights.append(w)
            selected_lins.append(lin)
            for vname, _ in lin.coeffs:
                var_names.add(vname)

        var_checks = 0
        for vname in sorted(var_names):
            raw_coeffs = [lin.map_dict().get(vname, 0) for lin in selected_lins]
            mags, negs = _split_signed_u64(raw_coeffs)
            inp = {"weights": weights, "mags": mags, "neg_flags": negs}
            w_res = wasm_cancel.run(inp)
            c_res = machine.run(fcat.functions["verify_farkas_var_cancel"], inp)
            if w_res != c_res:
                raise AssertionError("DAJ Core and Wasm Farkas kernels disagreed on variable cancellation")
            if "err" in w_res:
                raise CertError("E-CERT-FARKAS", f"DAJ Wasm Farkas kernel rejected variable {vname}: {w_res['err']}")
            var_checks += 1

        c_mags, c_negs = _split_signed_u64([lin.const for lin in selected_lins])
        c_inp = {"weights": weights, "mags": c_mags, "neg_flags": c_negs}
        w_const = wasm_const.run(c_inp)
        c_const = machine.run(fcat.functions["verify_farkas_const_contradiction"], c_inp)
        if w_const != c_const:
            raise AssertionError("DAJ Core and Wasm Farkas kernels disagreed on constant contradiction")
        if "err" in w_const:
            raise CertError("E-CERT-FARKAS", f"DAJ Wasm Farkas kernel rejected constant sum: {w_const['err']}")
        return 1, var_checks

    if rule == "split_or":
        disj = flat[node["or_index"]][1]
        f_nodes = 0
        v_cols = 0
        for d, sub in zip(disj, node["branches"], strict=True):
            fn_c, vc_c = _verify_farkas_nodes_in_daj_wasm([*flat, d], sub)
            f_nodes += fn_c
            v_cols += vc_c
        return f_nodes, v_cols

    if rule == "split_pivot":
        pivot = formula_from_json(node["pivot"])
        f1, v1 = _verify_farkas_nodes_in_daj_wasm([*flat, pivot], node["if_true"])
        f2, v2 = _verify_farkas_nodes_in_daj_wasm([*flat, f_not(pivot)], node["if_false"])
        return f1 + f2, v1 + v2

    raise CertError("E-CERT-RULE", f"unknown proof rule {rule!r}")


def verify_certificate_with_daj_kernel(
    cert: dict,
    body_source: str,
    *,
    spec_source: str | None = None,
    types_source: str = "",
) -> dict[str, Any]:
    """Verify `.dajcert` via both solver-free `cert_checker.py` AND Z3-verified DAJ Wasm Farkas kernel."""
    fcat = load_farkas_kernel()
    types, _, fn = parse_types_and_function(body_source, spec_source=spec_source, types_source=types_source)
    obligations = extract_obligations(fn, types)

    # First run the DAJ Wasm Farkas kernel over every obligation's proof tree so tampered Farkas witnesses
    # are caught directly by the compiled DAJ Wasm kernel!
    cert_vcs = cert.get("obligations") if isinstance(cert, dict) else None
    farkas_nodes_checked = 0
    variable_columns_checked = 0
    if isinstance(cert_vcs, list) and len(cert_vcs) == len(obligations):
        for expected, entry in zip(obligations, cert_vcs, strict=True):
            if isinstance(entry, dict) and isinstance(entry.get("proof"), dict):
                ref_facts = [*expected.assumptions, f_not(expected.claim)]
                fn_c, vc_c = _verify_farkas_nodes_in_daj_wasm(ref_facts, entry["proof"])
                farkas_nodes_checked += fn_c
                variable_columns_checked += vc_c

    # Run full structural/hash/VC check via solver-free `cert_checker`
    base_verdict = check_certificate(cert, body_source, spec_source=spec_source, types_source=types_source)
    c99_farkas = qualify_c_backend(
        "",
        [{"acc": {"pos_sum": 0, "neg_sum": 0}, "weight": 2, "mag": 3, "is_neg": 1}],
        fn_name="farkas_accum_step",
        catalogue=fcat,
    )
    return {
        **base_verdict,
        "daj_wasm_farkas_nodes_checked": farkas_nodes_checked,
        "daj_wasm_variable_columns_checked": variable_columns_checked,
        "farkas_c99_ub_free": bool(
            c99_farkas["audit"]["zero_dynamic_malloc"] and c99_farkas["audit"]["zero_signed_overflow_ub"]
        ),
    }


def command(args) -> int:
    if args.certify:
        body_src = Path(args.certify).read_text(encoding="utf-8")
        spec_src = Path(args.against).read_text(encoding="utf-8") if args.against else None
        types_src = Path(args.types).read_text(encoding="utf-8") if args.types else ""
        cert = generate_certificate(body_src, spec_source=spec_src, types_source=types_src)
        rep = verify_certificate_with_daj_kernel(cert, body_src, spec_source=spec_src, types_source=types_src)
        print(json.dumps(rep, indent=2))
        return 0

    if not args.block:
        raise ValueError("supply either --block '<daj_block>' or --certify <file.daj>")
    params: list[tuple[str, str]] = []
    for item in args.param:
        pname, pty = item.split(":", 1)
        params.append((pname.strip(), pty.strip()))
    cases = [json.loads(args.inputs)] if args.inputs else []
    if cases:
        rep = verify_block_fixed_point(args.block, params, cases)
    else:
        art1 = compile_block_in_daj(args.block, params, stage_mode="core")
        art2 = compile_block_in_daj(args.block, params, stage_mode="wasm")
        rep = {
            "status": "compiled",
            "result_type": art2.result_type,
            "let_locals_count": art2.let_locals_count,
            "wasm_size_bytes": len(art2.wasm_bytes),
            "stage1_sha256": art1.wasm_sha256,
            "stage2_sha256": art2.wasm_sha256,
            "byte_identical": art1.wasm_bytes == art2.wasm_bytes,
        }
    print(json.dumps(rep, indent=2))
    return 0

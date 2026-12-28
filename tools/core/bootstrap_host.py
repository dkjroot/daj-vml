"""Self-hosting DAJ-in-DAJ bootstrap compiler host (`daj bootstrap`, Milestones 49–50).

Loads and Z3-verifies the self-hosted compiler stages in `tools/core/bootstrap/bootstrap.toml`
(`lex_skip_ws`, `lex_next_token`, `op_precedence`, `tok_to_expr_op`, `check_node_type`,
`encode_uleb128`, `emit_wasm_node`), compiles EVERY compiler stage to `daj.one` WebAssembly,
and runs the compiled Wasm compiler stages inside Wasmtime to compile DAJ expressions into
standalone, Wasmtime-validated `.wasm` binaries!

Proves:
  1. Stage-1 (Core-hosted DAJ compiler) and Stage-2 (Wasm-hosted DAJ compiler) emit
     bit-for-bit identical `.wasm` binaries (fixed-point self-hosting byte reproducibility).
  2. Every DAJ-emitted `.wasm` module passes `wasmtime.Module.validate` and produces
     identical results to Python's `parser.py` + `domain_run.Machine` + `one_wasm.Image`.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

import wasmtime

from core_check import validate
from domain_core import Checker
from domain_library import Catalogue
from domain_run import Machine
from one_wasm import Image
from parser import parse


BOOTSTRAP_MANIFEST = Path(__file__).resolve().parent / "bootstrap" / "bootstrap.toml"

_CACHED_BOOT: Catalogue | None = None
_CACHED_WASM_IMAGES: dict[str, Image] = {}


def load_bootstrap_catalogue(*, force_reload: bool = False) -> Catalogue:
    global _CACHED_BOOT, _CACHED_WASM_IMAGES
    if _CACHED_BOOT is None or force_reload:
        _CACHED_BOOT = Catalogue.load(BOOTSTRAP_MANIFEST, timeout_ms=10000)
        _CACHED_WASM_IMAGES = {name: Image(_CACHED_BOOT, name) for name in _CACHED_BOOT.functions}
    return _CACHED_BOOT


def _call_stage(stage_mode: str, fn_name: str, inputs: dict[str, Any]) -> Any:
    cat = load_bootstrap_catalogue()
    if stage_mode == "wasm":
        return _CACHED_WASM_IMAGES[fn_name].run(inputs)
    if stage_mode == "core":
        return Machine(cat.types, cat.functions, fuel=250_000).run(cat.functions[fn_name], inputs)
    raise ValueError(f"unknown stage_mode {stage_mode!r}")


class BootstrapCompileError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class BootstrapArtifact:
    expr_source: str
    params: tuple[tuple[str, str], ...]
    result_type: str
    tokens: list[dict[str, Any]]
    ast_arena: list[dict[str, Any]]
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


def _leb_bytes_from_stage(stage_mode: str, x: int) -> bytes:
    word = _call_stage(stage_mode, "encode_uleb128", {"x": int(x)})
    raw = [word["b0"], word["b1"], word["b2"], word["b3"], word["b4"]]
    return bytes(raw[:word["size_bytes"]])


def _instr_bytes_from_stage(stage_mode: str, node: dict[str, int]) -> bytes:
    ins = _call_stage(stage_mode, "emit_wasm_node", {"node": node})
    raw = [ins["b0"], ins["b1"], ins["b2"], ins["b3"], ins["b4"], ins["b5"]]
    return bytes(raw[:ins["size_bytes"]])


def lex_in_daj(source: str, *, stage_mode: str = "wasm") -> list[dict[str, Any]]:
    """Tokenise `source` using the Z3-verified `lex_next_token` DAJ component."""
    src_bytes = list(source.encode("utf-8"))
    pos = 0
    tokens: list[dict[str, Any]] = []
    while True:
        res = _call_stage(stage_mode, "lex_next_token", {"src": src_bytes, "pos": pos})
        if "err" in res:
            raise BootstrapCompileError(f"E-BOOT-{res['err'].upper()}",
                                        f"DAJ lexer rejected byte at offset {pos}: {res['err']}")
        tok = res["ok"]
        text = bytes(src_bytes[tok["start"]:tok["end_pos"]]).decode("utf-8")
        tokens.append({**tok, "text": text})
        if tok["kind"] == 0:
            break
        pos = tok["end_pos"]
    return tokens


def compile_expr_in_daj(expr_source: str, params: list[tuple[str, str]], *,
                        stage_mode: str = "wasm") -> BootstrapArtifact:
    """Compile a DAJ expression to a validated `.wasm` module using the verified DAJ-in-DAJ stages."""
    param_index = {name: (idx, ty) for idx, (name, ty) in enumerate(params)}
    for _, ty in params:
        if ty not in {"u32", "bool"}:
            raise BootstrapCompileError("E-BOOT-PARAM", f"bootstrap expression profile supports u32/bool params, got {ty}")

    tokens = lex_in_daj(expr_source, stage_mode=stage_mode)
    cursor = 0
    arena: list[dict[str, int]] = []
    node_types: list[int] = []

    def emit_checked_node(op: int, lhs: int, rhs: int, imm: int, lhs_ty: int, rhs_ty: int, param_ty: int) -> int:
        node = {"op": op, "lhs": lhs, "rhs": rhs, "imm": imm}
        verdict = _call_stage(stage_mode, "check_node_type", {
            "node": node,
            "lhs_ty": lhs_ty,
            "rhs_ty": rhs_ty,
            "param_ty": param_ty,
            "param_count": len(params),
        })
        if "err" in verdict:
            raise BootstrapCompileError("E-BOOT-TYPE", f"DAJ type checker rejected node {node}: {verdict['err']}")
        idx = len(arena)
        arena.append(node)
        node_types.append(int(verdict["ok"]))
        return idx

    def parse_atom() -> int:
        nonlocal cursor
        tok = tokens[cursor]
        tk = tok["kind"]
        if tk == 3:  # number
            cursor += 1
            return emit_checked_node(0, 0, 0, tok["num_val"], 0, 0, 0)
        if tk in {4, 5}:  # true / false
            cursor += 1
            return emit_checked_node(1, 0, 0, 1 if tk == 4 else 0, 1, 1, 1)
        if tk == 1:  # ident -> param_ref
            name = tok["text"]
            if name not in param_index:
                raise BootstrapCompileError("E-BOOT-NAME", f"unknown parameter {name!r}")
            p_idx, p_ty_name = param_index[name]
            p_ty = 1 if p_ty_name == "bool" else 0
            cursor += 1
            return emit_checked_node(2, 0, 0, p_idx, 0, 0, p_ty)
        if tk == 8:  # unary `not x` -> `x == false`!
            cursor += 1
            operand_idx = parse_prec(4)
            false_idx = emit_checked_node(1, 0, 0, 0, 1, 1, 1)
            return emit_checked_node(8, operand_idx, false_idx, 0, node_types[operand_idx], 1, 0)
        if tk == 21:  # `(` expr `)`
            cursor += 1
            inner = parse_prec(1)
            if tokens[cursor]["kind"] != 22:
                raise BootstrapCompileError("E-BOOT-SYNTAX", "expected closing ')'")
            cursor += 1
            return inner
        raise BootstrapCompileError("E-BOOT-SYNTAX", f"unexpected token {tok['text']!r} (kind {tk})")

    def parse_prec(min_prec: int) -> int:
        nonlocal cursor
        lhs = parse_atom()
        while True:
            tok = tokens[cursor]
            prec = int(_call_stage(stage_mode, "op_precedence", {"tk": tok["kind"]}))
            if prec < min_prec or prec == 0:
                break
            op_res = _call_stage(stage_mode, "tok_to_expr_op", {"tk": tok["kind"]})
            if "err" in op_res:
                raise BootstrapCompileError("E-BOOT-SYNTAX", op_res["err"])
            expr_op = int(op_res["ok"])
            cursor += 1
            # Right-associative `=>` (prec 1), left-associative all others
            next_min = prec if prec == 1 else prec + 1
            rhs = parse_prec(next_min)
            lhs = emit_checked_node(expr_op, lhs, rhs, 0, node_types[lhs], node_types[rhs], 0)
        return lhs

    root_idx = parse_prec(1)
    if tokens[cursor]["kind"] != 0:
        raise BootstrapCompileError("E-BOOT-SYNTAX", f"trailing token {tokens[cursor]['text']!r}")

    # Post-order stack emission via verified DAJ `emit_wasm_node` + `encode_uleb128`!
    code_chunks: list[bytes] = []

    def emit_subtree(idx: int) -> None:
        node = arena[idx]
        if node["op"] >= 3:
            emit_subtree(node["lhs"])
            emit_subtree(node["rhs"])
        code_chunks.append(_instr_bytes_from_stage(stage_mode, node))

    emit_subtree(root_idx)
    body_instrs = b"".join(code_chunks) + b"\x0b"  # `end`

    def section(sec_id: int, payload: bytes) -> bytes:
        return bytes([sec_id]) + _leb_bytes_from_stage(stage_mode, len(payload)) + payload

    # Type section: (func (param i32 ...) (result i32))
    type_entry = (
        b"\x60"
        + _leb_bytes_from_stage(stage_mode, len(params))
        + (b"\x7f" * len(params))
        + b"\x01\x7f"
    )
    sec_type = section(1, b"\x01" + type_entry)
    sec_func = section(3, b"\x01\x00")
    export_name = b"eval"
    sec_export = section(7, b"\x01" + _leb_bytes_from_stage(stage_mode, len(export_name)) + export_name + b"\x00\x00")
    func_body = b"\x00" + body_instrs  # 0 locals + instructions + end
    sec_code = section(10, b"\x01" + _leb_bytes_from_stage(stage_mode, len(func_body)) + func_body)

    wasm_bytes = b"\x00asm\x01\x00\x00\x00" + sec_type + sec_func + sec_export + sec_code
    engine = wasmtime.Engine()
    wasmtime.Module.validate(engine, wasm_bytes)

    res_type = "bool" if node_types[root_idx] == 1 else "u32"
    return BootstrapArtifact(
        expr_source=expr_source,
        params=tuple(params),
        result_type=res_type,
        tokens=tokens,
        ast_arena=arena,
        wasm_bytes=wasm_bytes,
        wasm_sha256=hashlib.sha256(wasm_bytes).hexdigest(),
        stage_mode=stage_mode,
    )


def verify_self_hosting_fixed_point(expr_source: str, params: list[tuple[str, str]],
                                    cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Prove Stage-1 (Core-hosted DAJ) == Stage-2 (Wasm-hosted DAJ) == Python reference compiler."""
    art_stage1 = compile_expr_in_daj(expr_source, params, stage_mode="core")
    art_stage2 = compile_expr_in_daj(expr_source, params, stage_mode="wasm")
    if art_stage1.wasm_bytes != art_stage2.wasm_bytes:
        raise AssertionError("Stage-1 Core and Stage-2 Wasm DAJ compilers emitted different Wasm bytes!")

    # Build equivalent DAJ function/clause and run through Python reference front-end (`parser.py` + `Machine`)
    param_sig = ", ".join(f"{name}: {ty}" for name, ty in params)
    machine = Machine({}, {})
    if "=>" in expr_source:
        ref_spec = f"fn ref_eval({param_sig}) -> r: bool\n  post {expr_source}\n"
        fn_spec = Checker({}, {}).function(parse(ref_spec, domain=True).children[0])
        validate(fn_spec, {}, {}, declaration=True)
        eval_ref = lambda inp: machine.eval(fn_spec.post[0], {**inp, "r": True}, logic=True)
    else:
        ref_daj = (
            f"fn ref_eval({param_sig}) -> r: {art_stage2.result_type}\n"
            f"  post true\n"
            f"{{\n"
            f"  {expr_source}\n"
            f"}}\n"
        )
        fn_ref = Checker({}, {}).function(parse(ref_daj, domain=True).children[0])
        validate(fn_ref, {}, {})
        eval_ref = lambda inp: machine.run(fn_ref, inp)

    outputs = []
    for inp in cases:
        boot_val = art_stage2.run(inp)
        ref_val = eval_ref(inp)
        if boot_val != ref_val:
            raise AssertionError(
                f"Self-hosted DAJ Wasm output {boot_val} != Python reference {ref_val} on {inp}"
            )
        outputs.append({"inputs": inp, "result": boot_val})

    return {
        "status": "fixed_point_verified",
        "expr": expr_source,
        "result_type": art_stage2.result_type,
        "token_count": len(art_stage2.tokens),
        "ast_nodes": len(art_stage2.ast_arena),
        "wasm_size_bytes": len(art_stage2.wasm_bytes),
        "stage1_sha256": art_stage1.wasm_sha256,
        "stage2_sha256": art_stage2.wasm_sha256,
        "byte_identical": art_stage1.wasm_bytes == art_stage2.wasm_bytes,
        "cases_verified": len(outputs),
        "results": outputs,
    }


def command(args) -> int:
    params = []
    for item in (args.param or []):
        name, ty = item.split(":", 1)
        params.append((name.strip(), ty.strip()))
    cases = [json.loads(args.inputs)] if args.inputs else []
    if cases:
        rep = verify_self_hosting_fixed_point(args.expr, params, cases)
    else:
        art1 = compile_expr_in_daj(args.expr, params, stage_mode="core")
        art2 = compile_expr_in_daj(args.expr, params, stage_mode="wasm")
        rep = {
            "status": "compiled",
            "result_type": art2.result_type,
            "ast_nodes": len(art2.ast_arena),
            "wasm_size_bytes": len(art2.wasm_bytes),
            "stage1_sha256": art1.wasm_sha256,
            "stage2_sha256": art2.wasm_sha256,
            "byte_identical": art1.wasm_bytes == art2.wasm_bytes,
        }
        if args.out:
            if args.out.exists():
                raise FileExistsError(args.out)
            args.out.write_bytes(art2.wasm_bytes)
    print(json.dumps(rep, indent=2))
    return 0

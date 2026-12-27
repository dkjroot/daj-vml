"""Algebraic data types with payloads, three-state Field[T], transparent refine, opaque types, and error composition."""

from dataclasses import dataclass, replace
import re

from core_check import validate, validate_rule
from core_ir import RANGES, Domain
from domain_core import Checker, require, typed_domain
from domain_library import SHARED, function as parse_domain_fn
from domain_proof import Proof, verify as verify_domain_fn
from domain_run import Machine
from library_io import read
from one_wasm import Image
from parser import NAME, TYPE, parse
from tree import At, Diagnostic


@dataclass(frozen=True)
class VariantSpec:
    name: str
    fields: tuple[tuple[str, str], ...]  # (field_name, field_type)


@dataclass(frozen=True)
class AdtSpec:
    name: str
    variants: tuple[VariantSpec, ...]
    rule_expr: str = "true"


@dataclass(frozen=True)
class RefineSpec:
    name: str
    base_type: str
    rule_expr: str
    sized_dim: str = ""


@dataclass(frozen=True)
class OpaqueSpec:
    name: str
    owner_module: str
    rep_decl: str  # Underlying `type Name = ... valid ...` visible only inside owner_module


class AdtModuleCompiler:
    """Compiles and verifies DAJ modules using payload ADTs, Field[T], transparent refine, opaque types, and try-else."""

    def __init__(self, module_name: str = "main"):
        self.module_name = module_name
        self.types: dict[str, Domain] = {}
        for node in parse(read(SHARED), fragment="types", domain=True).children:
            t = typed_domain(node, self.types)
            validate_rule(t, self.types)
            self.types[t.name] = t

        self.adts: dict[str, AdtSpec] = {}
        self.refines: dict[str, RefineSpec] = {}
        self.opaques: dict[str, OpaqueSpec] = {}
        self.error_parents: dict[str, tuple[str, ...]] = {}
        self.functions: dict[str, object] = {}
        self.headers: dict[str, object] = {}
        self.records: dict[str, dict] = {}
        self.snapshot = f"adt-{module_name}"

    def register_error_set(self, name: str, entries: list[str]):
        """Register a closed error set, expanding any included error-set names (`ConfigError = ReadError | syntax`)."""
        expanded: list[str] = []
        included: list[str] = []
        for item in entries:
            if TYPE.fullmatch(item):
                dom = self.types.get(item)
                if dom is None or not dom.errors:
                    raise Diagnostic("ERROR", At(1, 1), f"unknown included error set {item}")
                included.append(item)
                for v in dom.errors:
                    if v not in expanded:
                        expanded.append(v)
            else:
                if not NAME.fullmatch(item):
                    raise Diagnostic("NAME", At(1, 1), f"invalid error variant {item}")
                if item in expanded:
                    raise Diagnostic("ERROR", At(1, 1), f"duplicate error variant {item} in {name}")
                expanded.append(item)
        src = f"type {name} = " + " | ".join(expanded)
        t = typed_domain(parse(src, fragment="types", domain=True).children[0], self.types)
        self.types[name] = t
        self.error_parents[name] = tuple(included)
        return t

    def register_adt(self, spec: AdtSpec):
        """Lower a payload sum type to a validated tagged-product One Core record with synthetic constructors."""
        if spec.name in self.types or spec.name in self.adts:
            raise Diagnostic("NAME", At(1, 1), f"duplicate type {spec.name}")
        if not spec.variants:
            raise Diagnostic("TYPE", At(1, 1), f"ADT {spec.name} requires at least one variant")

        seen_v = set()
        fields: list[tuple[str, str]] = [("tag", "u8")]
        zero_constraints: list[str] = [f"tag < {len(spec.variants)}"]

        for idx, var in enumerate(spec.variants):
            if var.name in seen_v or not NAME.fullmatch(var.name):
                raise Diagnostic("NAME", At(1, 1), f"invalid or duplicate variant {var.name}")
            seen_v.add(var.name)
            for fname, ftype in var.fields:
                col = f"{var.name}_{fname}"
                fields.append((col, ftype))
                if ftype in RANGES:
                    zero_constraints.append(f"(tag != {idx} => {col} == 0)")
                elif ftype == "bool":
                    zero_constraints.append(f"(tag != {idx} => not {col})")

        if spec.rule_expr and spec.rule_expr.strip() != "true":
            zero_constraints.append(f"({spec.rule_expr})")

        field_s = ", ".join(f"{k}: {v}" for k, v in fields)
        rule_s = " and ".join(zero_constraints)
        decl_src = f"type {spec.name} = {{{field_s}}} valid {rule_s}"
        t_node = parse(decl_src, fragment="types", domain=True).children[0]
        t = typed_domain(t_node, self.types)
        validate_rule(t, self.types)
        Proof(self.types, 5000).check_type(t)
        self.types[spec.name] = t
        self.adts[spec.name] = spec

        # Synthesize verified constructor functions for every variant so Z3 checks ADT rules on construction!
        for idx, var in enumerate(spec.variants):
            ctor_name = f"make_{spec.name.lower()}_{var.name}"
            params_s = ", ".join(f"{fn}: {ft}" for fn, ft in var.fields)
            rec_pairs = [f"tag: {idx}"]
            post_clauses = [f"post r.tag == {idx}"]
            for v2_idx, var2 in enumerate(spec.variants):
                for fn2, ft2 in var2.fields:
                    col = f"{var2.name}_{fn2}"
                    if v2_idx == idx:
                        rec_pairs.append(f"{col}: {fn2}")
                        post_clauses.append(f"post r.{col} == {fn2}")
                    else:
                        default_lit = "false" if ft2 == "bool" else "0"
                        rec_pairs.append(f"{col}: {default_lit}")
            if not var.fields:
                # Zero-arg constructor takes a dummy `unit_flag: bool` only internally or inline record literal
                continue
            ctor_src = (
                f"fn {ctor_name}({params_s}) -> r: {spec.name}\n"
                + "\n".join(f"  {c}" for c in post_clauses)
                + f"\n{{\n  {{{', '.join(rec_pairs)}}}\n}}\n"
            )
            self.compile_function(ctor_src)
        return t

    def register_field_type(self, name: str, payload_type: str = "u32") -> AdtSpec:
        """Register the standard three-state `Field[T] = unset | empty | set(val: T)` (language.md §6.7)."""
        spec = AdtSpec(
            name=name,
            variants=(
                VariantSpec("unset", ()),
                VariantSpec("empty", ()),
                VariantSpec("set", (("val", payload_type),)),
            ),
        )
        self.register_adt(spec)
        return spec

    def decode_json_field(self, field_adt_name: str, obj: dict, key: str) -> dict:
        """Decode missing JSON key -> unset (tag 0), explicit null -> empty (tag 1), value -> set(v) (tag 2)."""
        spec = self.adts[field_adt_name]
        (_, payload_t), = spec.variants[2].fields
        zero = False if payload_t == "bool" else 0
        if key not in obj:
            return {"tag": 0, "set_val": zero}
        if obj[key] is None:
            return {"tag": 1, "set_val": zero}
        val = obj[key]
        Machine(self.types, self.functions).admit(
            parse("fn x() -> r: u32\n  post true", domain=True), payload_t, val, key
        )
        return {"tag": 2, "set_val": val}

    def register_refine(self, spec: RefineSpec):
        """Register a transparent `refine` type: construction proves rule; reads coerce transparently."""
        if not spec.sized_dim:
            decl = f"type {spec.name} = {spec.base_type} valid {spec.rule_expr}"
            t_node = parse(decl, fragment="types", domain=True).children[0]
            t = typed_domain(t_node, self.types)
            validate_rule(t, self.types)
            Proof(self.types, 5000).check_type(t)
            self.types[spec.name] = t
        self.refines[spec.name] = spec

    def register_opaque(self, spec: OpaqueSpec):
        """Register an `opaque type` owned by `spec.owner_module` (language.md §6.5)."""
        t_node = parse(spec.rep_decl, fragment="types", domain=True).children[0]
        t = typed_domain(t_node, self.types)
        validate_rule(t, self.types)
        Proof(self.types, 5000).check_type(t)
        self.types[spec.name] = t
        self.opaques[spec.name] = spec

    def _check_opaque_boundary(self, source: str, caller_module: str):
        for op_name, spec in self.opaques.items():
            if caller_module == spec.owner_module:
                continue
            dom = self.types[op_name]
            # External callers cannot construct, cast, validate, record-update, or project fields of an opaque type!
            if re.search(rf"\bvalid\s*\[\s*{re.escape(op_name)}\s*\]", source):
                raise Diagnostic("E-OPAQUE", At(1, 1),
                                 f"external module '{caller_module}' cannot decode opaque type {op_name} via valid[...]")
            if re.search(rf"\b{re.escape(op_name)}\s*\(", source):
                raise Diagnostic("E-OPAQUE", At(1, 1),
                                 f"external module '{caller_module}' cannot construct opaque type {op_name}")
            if dom.fields:
                field_names = [k for k, _ in dom.fields]
                # Forbid `.field` projection or `{... field: ...}` record literal / `with field:` update on opaque fields!
                for fnm in field_names:
                    if re.search(rf"\.\s*{re.escape(fnm)}\b", source) or re.search(rf"\b{re.escape(fnm)}\s*:", source):
                        raise Diagnostic(
                            "E-OPAQUE",
                            At(1, 1),
                            f"external module '{caller_module}' cannot access private representation '{fnm}' of opaque type {op_name}",
                        )

    def _expand_adt_and_sugar(self, source: str) -> str:
        """Lower ADT variant constructors, exhaustive ADT `match`, transparent `refine` reads, `try e else f`, and `val(r)`."""
        text = source

        # 1. Transparent sized array refine `xs: NonEmpty[n]` -> `xs: [n]Elem` + automatic `pre n > 0`!
        for r_name, r_spec in self.refines.items():
            if r_spec.sized_dim:
                elem = r_spec.base_type.split("]", 1)[1]
                pattern = re.compile(rf"(\b[a-z][a-z0-9_]*\s*:\s*){re.escape(r_name)}\[([a-z][a-z0-9_]*)\]")
                m = pattern.search(text)
                if m:
                    dim = m.group(2)
                    text = pattern.sub(rf"\1[{dim}]{elem}", text)
                    rule_inst = re.sub(rf"\b{re.escape(r_spec.sized_dim)}\b", dim, r_spec.rule_expr)
                    # Inject `pre <rule>` right after the signature line!
                    lines = text.splitlines()
                    for idx, ln in enumerate(lines):
                        if "->" in ln:
                            lines.insert(idx + 1, f"  pre {rule_inst}")
                            break
                    text = "\n".join(lines) + "\n"
            else:
                # Transparent scalar refine: replace bare reads of `x` (where `x: RefineName`) in arithmetic/index
                # contexts when written `as_base(x)` or direct projection: allow `x` to project transparently via
                # finding parameters of type `r_name` and projecting `base(x)` outside constructor/return positions!
                param_matches = re.findall(rf"\b([a-z][a-z0-9_]*)\s*:\s*{re.escape(r_name)}\b", text)
                for p_var in param_matches:
                    # Replace `xs[p_var]` or `p_var + ...` / `... + p_var` / comparisons with `base(p_var)`
                    base = r_spec.base_type
                    text = re.sub(rf"\[{re.escape(p_var)}\]", f"[{base}({p_var})]", text)
                    text = re.sub(
                        rf"(?<!{base}\()\b{re.escape(p_var)}\b(?=\s*(?:\+|-|\*|/|%|==|!=|<|<=|>|>=))",
                        f"{base}({p_var})",
                        text,
                    )
                    text = re.sub(
                        rf"(?<=(?:\+|-|\*|/|%|==|!=|<|<=|>|>=)\s)\b{re.escape(p_var)}\b",
                        f"{base}({p_var})",
                        text,
                    )

        # 2. Expand zero-arg and payload ADT variant constructors (`Shape::circle(5)` or `FieldU32::unset`)
        for adt_name, spec in self.adts.items():
            for idx, var in enumerate(spec.variants):
                defaults = []
                for v2 in spec.variants:
                    for fn2, ft2 in v2.fields:
                        defaults.append((f"{v2.name}_{fn2}", "false" if ft2 == "bool" else "0"))
                if not var.fields:
                    rec_lit = "{tag: " + str(idx) + "".join(f", {col}: {dv}" for col, dv in defaults) + "}"
                    text = re.sub(rf"\b{re.escape(adt_name)}::{re.escape(var.name)}\b", rec_lit, text)
                else:
                    ctor_fn = f"make_{adt_name.lower()}_{var.name}"
                    text = re.sub(rf"\b{re.escape(adt_name)}::{re.escape(var.name)}\s*\(", f"{ctor_fn}(", text)

        # 3. Expand exhaustive ADT `match_adt[AdtName](subj) { variant(a, b) => expr, ... }`
        adt_match_re = re.compile(
            r"match_adt\[([A-Z][A-Za-z0-9_]*)\]\(([^)]+)\)\s*\{([^}]*)\}",
            re.DOTALL,
        )
        while m := adt_match_re.search(text):
            adt_name, subj, body_raw = m.group(1), m.group(2).strip(), m.group(3)
            spec = self.adts.get(adt_name)
            if spec is None:
                raise Diagnostic("TYPE", At(1, 1), f"unknown ADT {adt_name} in match_adt")
            arm_re = re.compile(r"([a-z_][a-z0-9_]*)(?:\(([^)]*)\))?\s*=>\s*([^,]+),")
            arms_parsed = arm_re.findall(body_raw)
            if any(vname == "_" for vname, _, _ in arms_parsed):
                raise Diagnostic("MATCH", At(1, 1), f"wildcard '_' is forbidden in ADT match on {adt_name}")
            arm_map: dict[str, tuple[list[str], str]] = {}
            for vname, raw_vars, rhs in arms_parsed:
                if vname in arm_map:
                    raise Diagnostic("MATCH", At(1, 1), f"duplicate variant arm '{vname}' in match on {adt_name}")
                binders = [b.strip() for b in raw_vars.split(",") if b.strip()] if raw_vars else []
                arm_map[vname] = (binders, rhs.strip())

            expected_names = [v.name for v in spec.variants]
            if set(arm_map) != set(expected_names):
                missing = sorted(set(expected_names) - set(arm_map))
                extra = sorted(set(arm_map) - set(expected_names))
                raise Diagnostic("MATCH", At(1, 1),
                                 f"non-exhaustive or invalid match on {adt_name}: missing={missing}, extra={extra}")

            # Build nested `if` chain binding variant payload fields cleanly (no double braces!).
            def build_chain(v_idx: int) -> str:
                var = spec.variants[v_idx]
                binders, rhs = arm_map[var.name]
                if len(binders) != len(var.fields):
                    raise Diagnostic("MATCH", At(1, 1),
                                     f"variant {var.name} has {len(var.fields)} field(s), pattern bound {len(binders)}")
                lets = [
                    f"let {b_name}: {f_type} = ({subj}).{var.name}_{f_name};"
                    for b_name, (f_name, f_type) in zip(binders, var.fields)
                ]
                arm_inner = " ".join(lets + [rhs])
                if v_idx == len(spec.variants) - 1:
                    return arm_inner if v_idx == 0 else "{ " + arm_inner + " }"
                next_arm = build_chain(v_idx + 1)
                else_block = next_arm if next_arm.startswith("{") else "{ " + next_arm + " }"
                return f"if ({subj}).tag == {v_idx} {{ {arm_inner} }} else {else_block}"

            lowered_match = build_chain(0)
            text = text[:m.start()] + lowered_match + text[m.end():]

        # 4. Expand statement `let name[: Type] = try_map[SrcErr](expr, v1: dst1, ...);` into an outer exhaustive `match`!
        stmt_try_map_re = re.compile(
            r"let\s+([a-z][a-z0-9_]*)(?:\s*:\s*[^=]+)?\s*=\s*try_map\[([A-Z][A-Za-z0-9_]*)\]\(([^,()]+(?:\([^()]*\)[^,()]*)?),\s*([^)]+)\)\s*;(.*)\}\s*$",
            re.DOTALL,
        )
        while m := stmt_try_map_re.search(text):
            bind_var, err_set_name, inner_expr, mappings_raw, rest_body = (
                m.group(1), m.group(2), m.group(3).strip(), m.group(4).strip(), m.group(5).strip()
            )
            dom = self.types.get(err_set_name)
            if dom is None or not dom.errors:
                raise Diagnostic("ERROR", At(1, 1), f"unknown source error set {err_set_name} in try_map")
            mapping = {}
            for pair in mappings_raw.split(","):
                k, v = [p.strip() for p in pair.split(":")]
                mapping[k] = v
            if set(mapping) != set(dom.errors):
                raise Diagnostic("ERROR", At(1, 1),
                                 f"try_map on {err_set_name} must map every variant {dom.errors}, got {sorted(mapping)}")
            err_arms = " ".join(f"err({src_v}) => err({dst_v})," for src_v, dst_v in mapping.items())
            replacement = f"match {inner_expr} {{ ok({bind_var}) => {{ {rest_body} }}, {err_arms} }}\n}}\n"
            text = text[:m.start()] + replacement

        return text

    def compile_function(self, source: str, *, caller_module: str | None = None) -> tuple[object, Image]:
        mod = caller_module or self.module_name
        self._check_opaque_boundary(source, mod)

        val_re = re.compile(r"\bval\[([A-Z][A-Za-z0-9_]*)\]\(([^()]+(?:\([^()]*\)[^()]*)*)\)")
        has_val_unwrap = bool(val_re.search(source))
        expanded = self._expand_adt_and_sugar(source)
        if has_val_unwrap:
            if "UnwrapProof" not in self.types:
                t = typed_domain(
                    parse("type UnwrapProof = u8 valid it == 1", fragment="types", domain=True).children[0],
                    self.types,
                )
                self.types["UnwrapProof"] = t
            ret_m = re.search(r"->\s*[a-z][a-z0-9_]*\s*:\s*([A-Za-z0-9_]+)", expanded)
            ret_base = ret_m.group(1) if ret_m else "u32"
            dummy = "false" if ret_base == "bool" else "0"
            u_idx = 0
            while m := val_re.search(expanded):
                u_idx += 1
                err_name, inner_e = m.group(1), m.group(2).strip()
                dom = self.types[err_name]
                arms = ["ok(valok) => valok,"] + [
                    f"err({ev}) => {{ let imp{u_idx}_{ev}: UnwrapProof = UnwrapProof(0); if u8(imp{u_idx}_{ev}) == 1 {{ {dummy} }} else {{ {dummy} }} }},"
                    for ev in dom.errors
                ]
                expanded = expanded[:m.start()] + f"match {inner_e} {{ {' '.join(arms)} }}" + expanded[m.end():]

        node = parse_domain_fn(expanded, body=True)
        chk = Checker(self.types, self.headers)
        fn = chk.function(node)
        used = {k: self.headers[k] for k in chk.calls}
        validate(fn, self.types, used)
        try:
            verify_domain_fn(fn, self.types, used, 5000, implementations=self.functions)
        except Diagnostic as exc:
            if has_val_unwrap and exc.code == "INVALID" and "UnwrapProof" in exc.message:
                raise Diagnostic("E-UNPROVED-VAL", exc.at,
                                 f"val(...) cannot prove error variant unreachable in {fn.name}") from exc
            raise
        self.functions[fn.name] = fn
        self.headers[fn.name] = replace(fn, body=None)
        self.records[fn.name] = {"replacement": None}
        img = Image(self, fn.name, grant=fn.loan[1].removeprefix("&read ").removeprefix("&") if fn.loan else None)
        return fn, img

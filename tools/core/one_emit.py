"""One Core / VIR to import-free WebAssembly. All values occupy one i64 word.

Records, options and arrays are pointers into a per-invocation arena (0 is none).
A checked call leaves its payload on the stack and its variant in $error.
All executable bodies lower through SSA/structured VIR (`vir.py`), using Perceus
in-place slot reuse for locally owned aggregates and proof-discharged facts.
"""

import json

from core_ir import Expr, RANGES, array_dim, element, type_name, variants
from domain_core import walk
from tree import Diagnostic
from vir import VirFunction, VirInstr, lower_function_to_vir, optimize_vir


MAX_ITEMS = 4096
BUDGET = 10_000_000
TRAPS = ("WASM", "PRECONDITION", "BOUNDS", "DIV_ZERO", "OVERFLOW", "FUEL", "TRAP_CHECK")
ARENA = f"""(memory (export "memory") 1 64)
(global $free (mut i32) (i32.const 8))
(global $error (export "error") (mut i32) (i32.const 0))
(global $trap (export "trap") (mut i32) (i32.const 0))
(global $fuel (mut i64) (i64.const {BUDGET}))
(func $fail (param $code i32)
  (global.set $trap (local.get $code))
  unreachable)
(func $charge (param $cost i64)
  (global.set $fuel (i64.sub (global.get $fuel) (local.get $cost)))
  (if (i64.lt_s (global.get $fuel) (i64.const 0)) (then (i32.const 5) (call $fail))))
(func $alloc (export "alloc") (param $words i64) (result i64)
  (local $p i32) (local $end i32) (local $need i32)
  (if (i64.gt_u (local.get $words)
        (i64.extend_i32_u (i32.shr_u (i32.xor (global.get $free) (i32.const -1)) (i32.const 3))))
    (then unreachable))
  (local.set $p (global.get $free))
  (local.set $end (i32.add (local.get $p)
    (i32.shl (i32.wrap_i64 (local.get $words)) (i32.const 3))))
  (local.set $need (i32.add (i32.shr_u (i32.sub (local.get $end) (i32.const 1)) (i32.const 16)) (i32.const 1)))
  (if (i32.gt_u (local.get $need) (memory.size)) (then
    (if (i32.eq (memory.grow (i32.sub (local.get $need) (memory.size))) (i32.const -1))
      (then unreachable))))
  (global.set $free (local.get $end))
  (i64.extend_i32_u (local.get $p)))
(func $reset_arena (export "reset_arena")
  (global.set $free (i32.const 8)))
(func $arena_used (export "arena_used") (result i32)
  (global.get $free))
(func $alloc_bytes (export "alloc_bytes") (param $n i64) (result i64)
  (if (i64.gt_u (local.get $n) (i64.const 4294967295)) (then unreachable))
  (call $alloc (i64.shr_u (i64.add (local.get $n) (i64.const 7)) (i64.const 3))))
(func $box (param $v i64) (result i64) (local $p i64)
  (local.set $p (call $alloc (i64.const 1)))
  (i64.store (i32.wrap_i64 (local.get $p)) (local.get $v))
  (local.get $p))
(func $copy_words (param $src i64) (param $n i64) (result i64) (local $dst i64)
  (call $charge (local.get $n))
  (local.set $dst (call $alloc (local.get $n)))
  (memory.copy (i32.wrap_i64 (local.get $dst)) (i32.wrap_i64 (local.get $src))
    (i32.shl (i32.wrap_i64 (local.get $n)) (i32.const 3)))
  (local.get $dst))
(func $copy_bytes (param $src i64) (param $n i64) (result i64) (local $dst i64)
  (call $charge (local.get $n))
  (local.set $dst (call $alloc_bytes (local.get $n)))
  (memory.copy (i32.wrap_i64 (local.get $dst)) (i32.wrap_i64 (local.get $src))
    (i32.wrap_i64 (local.get $n)))
  (local.get $dst))
(func $index_addr (param $base i64) (param $idx i64) (param $len i64) (result i32)
  (if (i64.ge_u (local.get $idx) (local.get $len)) (then (i32.const 2) (call $fail)))
  (i32.wrap_i64 (i64.add (local.get $base) (i64.shl (local.get $idx) (i32.const 3 if False else 3)))))
(func $byte_addr (param $base i64) (param $idx i64) (param $len i64) (result i32)
  (if (i64.ge_u (local.get $idx) (local.get $len)) (then (i32.const 2) (call $fail)))
  (i32.wrap_i64 (i64.add (local.get $base) (local.get $idx))))
""".replace("(i32.const 3 if False else 3)", "(i64.const 3)") + """(func $nz (param $v i64) (result i64)
  (if (i64.eqz (local.get $v)) (then (i32.const 3) (call $fail)))
  (local.get $v))
(func $fit_u8 (param $v i64) (result i64)
  (if (i64.gt_u (local.get $v) (i64.const 255)) (then (i32.const 4) (call $fail)))
  (local.get $v))
(func $fit_u32 (param $v i64) (result i64)
  (if (i64.gt_u (local.get $v) (i64.const 4294967295)) (then (i32.const 4) (call $fail)))
  (local.get $v))
(func $fit_i32 (param $v i64) (result i64)
  (if (i32.or (i64.lt_s (local.get $v) (i64.const -2147483648))
              (i64.gt_s (local.get $v) (i64.const 2147483647)))
    (then (i32.const 4) (call $fail)))
  (local.get $v))
(func $add_u64 (param $a i64) (param $b i64) (result i64) (local $r i64)
  (local.set $r (i64.add (local.get $a) (local.get $b)))
  (if (i64.lt_u (local.get $r) (local.get $a)) (then (i32.const 4) (call $fail)))
  (local.get $r))
(func $sub_u64 (param $a i64) (param $b i64) (result i64)
  (if (i64.lt_u (local.get $a) (local.get $b)) (then (i32.const 4) (call $fail)))
  (i64.sub (local.get $a) (local.get $b)))
(func $mul_u64 (param $a i64) (param $b i64) (result i64) (local $r i64)
  (local.set $r (i64.mul (local.get $a) (local.get $b)))
  (if (i32.eqz (i64.eqz (local.get $b)))
    (then (if (i64.ne (i64.div_u (local.get $r) (local.get $b)) (local.get $a))
      (then (i32.const 4) (call $fail)))))
  (local.get $r))
"""


def address(base, index):
    return f"{base} {index} i64.const 8 i64.mul i64.add i32.wrap_i64"


def const_i64(text):
    val = int(text)
    if val >= 2**63:
        val -= 2**64
    return f"i64.const {val}"


def unsupported(node, detail):
    raise Diagnostic("UNSUPPORTED", node.at, f"One Core Wasm cannot lower {detail}")


def _effective_budget(max_items: int) -> int:
    if max_items <= MAX_ITEMS:
        return BUDGET
    return max(BUDGET, max_items * 8000)


def _arena_wat(max_items: int) -> str:
    if max_items <= MAX_ITEMS:
        return ARENA
    eff_b = _effective_budget(max_items)
    return (
        ARENA.replace('(memory (export "memory") 1 64)', '(memory (export "memory") 1 65536)')
        .replace(f"(i64.const {BUDGET})", f"(i64.const {eff_b})")
    )


class Emitter:
    def __init__(self, lib, name, *, keep_checks=False, optimize=False, max_items=MAX_ITEMS):
        self.lib = lib
        self.name = name
        self.keep_checks = keep_checks
        self.optimize = optimize
        self.max_items = max_items
        self.names = []
        self.labels = 0
        self.pre_lowered = True
        self.elide_proved_checks = not getattr(lib, "draft", False)
        self.omitted_preconditions = {}
        self.omitted_constructions = {}
        self.omitted_checks = {}
        self.vir_functions: dict[str, VirFunction] = {}
        self.vir_perceus: dict[str, dict] = {}
        self.tags = ["", "invalid"] + sorted({v for t in lib.types.values() for v in t.errors} - {"invalid"})

        pending = [name]
        seen = set()
        while pending:
            k = pending.pop()
            if k in seen:
                continue
            seen.add(k)
            fn = lib.functions[k]
            if lib.records[k].get("replacement"):
                unsupported(fn, "deprecated entries")
            self.names.append(k)
            pending.extend(reversed([node.value for node in walk(fn.body) if node.op == "call"]))

        max_fixed = 0
        seen_types = set()

        def scan_const_cap(kind_s: str):
            nonlocal max_fixed
            base_s = kind_s.split("!")[0]
            while base_s.startswith("?"):
                base_s = base_s[1:]
            if base_s.startswith("["):
                d_s = array_dim(base_s)
                if d_s.isdigit():
                    max_fixed = max(max_fixed, int(d_s))
                scan_const_cap(element(base_s))
                return
            if base_s in lib.types and base_s not in seen_types:
                seen_types.add(base_s)
                dom_s = lib.types[base_s]
                for _, fk_s in dom_s.fields:
                    scan_const_cap(fk_s)

        for fn_k in self.names:
            f_obj = lib.functions[fn_k]
            for _, pk_s in f_obj.params:
                scan_const_cap(pk_s)
            scan_const_cap(f_obj.kind)
            if f_obj.body is not None:
                for sub_e in walk(f_obj.body):
                    scan_const_cap(sub_e.kind)
        if max_fixed > self.max_items:
            self.max_items = max_fixed

    def module(self):
        functions = "\n".join(self.function(self.lib.functions[k]) for k in self.names)
        boundary = ""
        if self.pre_lowered:
            try:
                boundary = self.browser_boundary()
            except Diagnostic as fault:
                if fault.code != "UNSUPPORTED":
                    raise
                boundary = ""
        return f"(module\n{_arena_wat(self.max_items)}\n{functions}\n{boundary})"

    def browser_boundary(self):
        fn = self.lib.functions[self.name]
        if fn.loan:
            return ""
        self.fn = None
        self.count = 0
        types, validators = {}, []

        def include(kind):
            name = kind.partition("]")[2] if kind.startswith("[") else kind
            while name.startswith("?"):
                name = name[1:]
            if name in types or name not in self.lib.types:
                return
            domain = self.lib.types[name]
            export = f"check{len(types)}"
            types[name] = dict(base=domain.base, fields=domain.fields, check=export)
            env = {"it": "local.get 0"} if domain.base else {}
            for i, (key, t) in enumerate(domain.fields):
                include(t)
                env[key] = address("local.get 0", f"i64.const {i}") + " i64.load"
            self.count = 0
            body = self.expr(domain.rule, env, rule=True)
            temps = " ".join(f"(local $t{i} i64)" for i in range(self.count))
            validators.append(f'(func (export "{export}") (param $p0 i64) (result i64) {temps} {body})')

        for _, kind in fn.params:
            include(kind)
        result = fn.kind.split("!")[0]
        include(result)
        errors = {self.tags.index(tag): tag for tag in variants(self.lib.types, fn.kind)}
        data = dict(version=1, name=self.name, params=fn.params, result=result, types=types,
                    errors=errors, capacity=self.max_items, snapshot=self.lib.snapshot)
        if fn.extra_sizes:
            data["sizes"] = list(fn.sizes)
        raw = json.dumps(data, separators=(",", ":")).encode()
        escaped = "".join(f"\\{b:02x}" for b in raw)
        return "\n".join(validators) + f'\n(@custom "daj.one" "{escaped}")\n'

    def function(self, fn):
        self.fn = fn
        self.count = 0
        self.slots = {}
        self.ssa_locals = {}
        self.owned_ssas = set()
        self.params = [k for k, _ in fn.params] + list(fn.sizes)
        env = {key: f"local.get $p{i}" for i, key in enumerate(self.params)}
        params = " ".join(f"(param $p{i} i64)" for i in range(len(self.params)))
        root = fn.name == self.name
        prolog = ["i64.const 1 call $charge"]
        if root:
            eff_b = _effective_budget(self.max_items)
            prolog = ["i32.const 0 global.set $error", "i32.const 0 global.set $trap",
                      f"i64.const {eff_b} global.set $fuel", *prolog]
            for sz_name in fn.sizes:
                prolog.append(f"{env[sz_name]} i64.const {self.max_items} i64.gt_u if i32.const 1 call $fail end")
            if fn.pre:
                saved = self.count
                try:
                    checks = [f"{self.expr(pre, env, rule=True)} i64.eqz if i32.const 1 call $fail end"
                              for pre in fn.pre]
                    prolog.extend(checks)
                except Diagnostic as fault:
                    if fault.code != "UNSUPPORTED":
                        raise
                    self.count = saved
                    self.pre_lowered = False
        elif fn.pre:
            if self.keep_checks:
                saved = self.count
                try:
                    checks = [f"{self.expr(pre, env, rule=True)} i64.eqz if i32.const 1 call $fail end"
                              for pre in fn.pre]
                    prolog.extend(checks)
                except Diagnostic as fault:
                    if fault.code != "UNSUPPORTED":
                        raise
                    self.count = saved
            else:
                self.omitted_preconditions[fn.name] = len(fn.pre)

        plane = self.lib.records.get(fn.name, {}).get("plane", "host")
        verified_facts = self.elide_proved_checks and not self.keep_checks
        vir_fn = lower_function_to_vir(fn, self.lib.types, verified=verified_facts, plane=plane)
        if self.optimize:
            vir_fn, _ = optimize_vir(vir_fn)
        self.vir_functions[fn.name] = vir_fn
        self.vir_perceus[fn.name] = vir_fn.perceus_stats

        self._tco_loop = ""
        self._tco_temps = ()
        if vir_fn.tail_recursive:
            self._tco_loop = f"$tco_{self.label()}"
            self._tco_temps = tuple(self.temp() for _ in range(len(self.params)))

        body = self.emit_vir_seq(vir_fn.instructions, env, top_level=True)
        if vir_fn.tail_recursive:
            body = f"(loop {self._tco_loop}\n{body}\nunreachable)\nunreachable"
        elif fn.body.kind == "never":
            body = f"{body}\nunreachable"
        self._tco_loop = ""
        self._tco_temps = ()
        temps = " ".join(f"(local $t{i} i64)" for i in range(self.count))
        export = '(export "run")' if root else ""
        return f"(func $f{self.names.index(fn.name)} {export} {params} (result i64) {temps}\n" + "\n".join([*prolog, body]) + ")"

    def temp(self):
        self.count += 1
        return f"$t{self.count-1}"

    def ssa_slot(self, ssa_name: str) -> str:
        if ssa_name not in self.ssa_locals:
            self.ssa_locals[ssa_name] = self.temp()
        return self.ssa_locals[ssa_name]

    def get_ssa(self, ssa_name: str) -> str:
        return f"local.get {self.ssa_locals[ssa_name]}"

    def label(self):
        self.labels += 1
        return self.labels

    def base_numeric(self, kind):
        if kind in self.lib.types and self.lib.types[kind].base:
            return self.lib.types[kind].base
        return kind

    def _cell_addr(self, loan_get: str, idx_code: str, field_name: str) -> str:
        _, kind = self.fn.loan
        domain = self.lib.types[type_name(kind)]
        (_, record), = domain.fields
        position = list(dict(self.lib.types[record].fields)).index(field_name)
        checked = f"{loan_get} {idx_code} i64.const {domain.size} call $index_addr i64.load"
        return address(checked, f"i64.const {position}")

    def _domain_rule_guard(self, type_name_s: str, val_slot: str, *, set_error: bool) -> list[str]:
        t = self.lib.types[type_name_s]
        nontrivial = t.rule is not None and not (t.rule.op == "bool" and t.rule.value == "true")
        if not nontrivial and not set_error:
            return []
        if t.base:
            rule_env = {"it": f"local.get {val_slot}"}
        else:
            shape = list(dict(t.fields))
            rule_env = {k: address(f"local.get {val_slot}", f"i64.const {i}") + " i64.load"
                        for i, k in enumerate(shape)}
        if set_error:
            pred = self.expr(t.rule, rule_env, rule=True)
            return [f"{pred} i64.eqz global.set $error"]
        if self.keep_checks or not self.elide_proved_checks:
            saved = self.count
            try:
                pred = self.expr(t.rule, rule_env, rule=True)
                return [f"{pred} i64.eqz if i32.const 1 call $fail end"]
            except Diagnostic as fault:
                if fault.code != "UNSUPPORTED":
                    raise
                self.count = saved
                return []
        self.omitted_constructions[self.fn.name] = self.omitted_constructions.get(self.fn.name, 0) + 1
        return []

    def emit_vir_seq(self, instrs: tuple[VirInstr, ...], param_env: dict[str, str], *, top_level: bool = False) -> str:
        code: list[str] = []
        n_get = param_env.get(self.fn.size, "") if self.fn.size else ""
        loan_get = param_env.get(self.fn.loan[0], "") if self.fn.loan else ""

        def dim_for_kind(k_str: str) -> str:
            d = array_dim(k_str)
            if d.isdigit():
                return f"i64.const {d}"
            return param_env.get(d, n_get) if d else n_get

        def is_byte_arr(k_str: str) -> bool:
            return k_str.startswith("[") and element(k_str) == "u8"

        def bind_dst(dst: str, val_expr: str):
            slot = self.ssa_slot(dst)
            code.append(f"{val_expr} local.set {slot}")

        for ins in instrs:
            op = ins.op
            if op in {"dup", "drop"}:
                continue
            if op in {"param", "loan_param"}:
                slot = self.ssa_slot(ins.dst)
                src = param_env[ins.imm]
                if op == "param" and ins.kind.startswith("["):
                    # Keep caller array buffer isolated if mutated via unboxed SSA copies
                    code.append(f"{src} local.set {slot}")
                else:
                    code.append(f"{src} local.set {slot}")
            elif op == "slot_init":
                slot = self.temp()
                self.slots[ins.imm] = slot
                val_c = self.get_ssa(ins.args[0])
                if ins.kind.startswith("[") and "fresh_array" not in ins.facts:
                    cp_fn = "$copy_bytes" if is_byte_arr(ins.kind) else "$copy_words"
                    val_c = f"{val_c} {dim_for_kind(ins.kind)} call {cp_fn}"
                code.append(f"{val_c} local.set {slot}")
            elif op == "slot_load":
                bind_dst(ins.dst, f"local.get {self.slots[ins.imm]}")
            elif op == "slot_store":
                slot = self.slots[ins.imm]
                val_c = self.get_ssa(ins.args[0])
                if ins.kind.startswith("[") and "fresh_array" not in ins.facts:
                    cp_fn = "$copy_bytes" if is_byte_arr(ins.kind) else "$copy_words"
                    val_c = f"{val_c} {dim_for_kind(ins.kind)} call {cp_fn}"
                code.append(f"{val_c} local.set {slot}")
            elif op == "slot_array_store":
                arr_slot = self.slots[ins.imm]
                idx_c = self.get_ssa(ins.args[0])
                val_c = self.get_ssa(ins.args[1])
                if is_byte_arr(ins.kind):
                    code.append(f"local.get {arr_slot} {idx_c} {dim_for_kind(ins.kind)} call $byte_addr {val_c} i64.store8")
                else:
                    code.append(f"local.get {arr_slot} {idx_c} {dim_for_kind(ins.kind)} call $index_addr {val_c} i64.store")
            elif op == "copy_array":
                res_slot = self.ssa_slot(ins.dst)
                cp_fn = "$copy_bytes" if is_byte_arr(ins.kind) else "$copy_words"
                code.append(f"{self.get_ssa(ins.args[0])} {dim_for_kind(ins.kind)} call {cp_fn} local.set {res_slot}")
                self.owned_ssas.add(ins.dst)
            elif op == "const_int":
                if not -(2**63) <= int(ins.imm) < 2**64:
                    unsupported(ins, "wide constant")
                bind_dst(ins.dst, const_i64(ins.imm))
            elif op == "const_bool":
                bind_dst(ins.dst, f"i64.const {int(ins.imm == 'true')}")
            elif op == "none":
                bind_dst(ins.dst, "i64.const 0")
            elif op == "some":
                bind_dst(ins.dst, f"{self.get_ssa(ins.args[0])} call $box")
            elif op in {"is_none", "is_some"}:
                cmp_w = "i64.eqz" if op == "is_none" else "i64.const 0 i64.ne"
                bind_dst(ins.dst, f"{self.get_ssa(ins.args[0])} {cmp_w} i64.extend_i32_u")
            elif op == "ok":
                bind_dst(ins.dst, self.get_ssa(ins.args[0]))
                code.append("i32.const 0 global.set $error")
            elif op == "err":
                code.append(f"i32.const {self.tags.index(ins.imm)} global.set $error")
                bind_dst(ins.dst, "i64.const 0")
            elif op == "try_prop":
                code.append("global.get $error if i64.const 0 return end")
                bind_dst(ins.dst, self.get_ssa(ins.args[0]))
            elif op == "val_unwrap":
                if self.keep_checks or "ok_proved" not in ins.facts:
                    code.append("global.get $error if i32.const 6 call $fail end")
                bind_dst(ins.dst, self.get_ssa(ins.args[0]))
            elif op == "cast":
                bind_dst(ins.dst, self.get_ssa(ins.args[0]))
            elif op == "construct_nominal":
                slot = self.ssa_slot(ins.dst)
                code.append(f"{self.get_ssa(ins.args[0])} local.set {slot}")
                code.extend(self._domain_rule_guard(ins.imm, slot, set_error=False))
            elif op == "validate_nominal":
                slot = self.ssa_slot(ins.dst)
                code.append(f"{self.get_ssa(ins.args[0])} local.set {slot}")
                code.extend(self._domain_rule_guard(ins.imm, slot, set_error=True))
            elif op in {"alloc_record", "validate_record"}:
                t = self.lib.types[ins.imm]
                slot = self.ssa_slot(ins.dst)
                code.append(f"i64.const {len(t.fields)} call $alloc local.set {slot}")
                for idx, arg_ssa in enumerate(ins.args):
                    addr = address(f"local.get {slot}", f"i64.const {idx}")
                    code.append(f"{addr} {self.get_ssa(arg_ssa)} i64.store")
                code.extend(self._domain_rule_guard(ins.imm, slot, set_error=(op == "validate_record")))
                self.owned_ssas.add(ins.dst)
            elif op in {"reuse_update_record", "copy_update_record"}:
                rec_name = ins.kind
                t = self.lib.types[rec_name]
                shape = list(dict(t.fields))
                src_ssa, val_ssa = ins.args
                slot = self.ssa_slot(ins.dst)
                if op == "reuse_update_record" and src_ssa in self.owned_ssas:
                    # Perceus in-place reuse: mutate uniquely owned frame record with ZERO allocation!
                    code.append(f"{self.get_ssa(src_ssa)} local.set {slot}")
                else:
                    code.append(f"{self.get_ssa(src_ssa)} i64.const {len(shape)} call $copy_words local.set {slot}")
                f_idx = shape.index(ins.imm)
                code.append(f"{address(f'local.get {slot}', f'i64.const {f_idx}')} {self.get_ssa(val_ssa)} i64.store")
                code.extend(self._domain_rule_guard(rec_name, slot, set_error=False))
                self.owned_ssas.add(ins.dst)
            elif op == "validate_record_update":
                rec_name = ins.imm
                t = self.lib.types[rec_name]
                shape = list(dict(t.fields))
                slot = self.ssa_slot(ins.dst)
                code.append(f"{self.get_ssa(ins.args[0])} i64.const {len(shape)} call $copy_words local.set {slot}")
                for (_, fname), f_ssa in zip(ins.region_meta, ins.args[1:], strict=True):
                    f_idx = shape.index(fname)
                    code.append(f"{address(f'local.get {slot}', f'i64.const {f_idx}')} {self.get_ssa(f_ssa)} i64.store")
                code.extend(self._domain_rule_guard(rec_name, slot, set_error=True))
                self.owned_ssas.add(ins.dst)
            elif op in {"reuse_update_array", "copy_update_array"}:
                src_ssa, idx_ssa, val_ssa = ins.args
                slot = self.ssa_slot(ins.dst)
                arr_dim_c = dim_for_kind(ins.kind)
                byte_mode = is_byte_arr(ins.kind)
                if op == "reuse_update_array" and src_ssa in self.owned_ssas:
                    code.append(f"{self.get_ssa(src_ssa)} local.set {slot}")
                else:
                    cp_fn = "$copy_bytes" if byte_mode else "$copy_words"
                    code.append(f"{self.get_ssa(src_ssa)} {arr_dim_c} call {cp_fn} local.set {slot}")
                if byte_mode:
                    code.append(f"local.get {slot} {self.get_ssa(idx_ssa)} {arr_dim_c} call $byte_addr {self.get_ssa(val_ssa)} i64.store8")
                else:
                    code.append(f"local.get {slot} {self.get_ssa(idx_ssa)} {arr_dim_c} call $index_addr {self.get_ssa(val_ssa)} i64.store")
                self.owned_ssas.add(ins.dst)
            elif op == "get_field":
                rec_kind = dict(ins.region_meta)["record_kind"]
                fields = list(dict(self.lib.types[rec_kind].fields))
                f_idx = fields.index(ins.imm)
                bind_dst(ins.dst, f"{address(self.get_ssa(ins.args[0]), f'i64.const {f_idx}')} i64.load")
            elif op == "len":
                d_meta = dict(ins.region_meta).get("dim", "")
                if d_meta.isdigit():
                    bind_dst(ins.dst, f"i64.const {d_meta}")
                else:
                    if not self.fn or not self.fn.sizes:
                        unsupported(ins, "unsized array length")
                    bind_dst(ins.dst, param_env.get(d_meta, n_get))
            elif op == "zeros":
                slot = self.ssa_slot(ins.dst)
                cnt_c = self.get_ssa(ins.args[0])
                if is_byte_arr(ins.kind):
                    code.append(
                        f"{cnt_c} call $charge {cnt_c} call $alloc_bytes local.tee {slot} i32.wrap_i64 i32.const 0 "
                        f"{cnt_c} i32.wrap_i64 memory.fill"
                    )
                else:
                    code.append(
                        f"{cnt_c} call $charge {cnt_c} call $alloc local.tee {slot} i32.wrap_i64 i32.const 0 "
                        f"{cnt_c} i32.wrap_i64 i32.const 3 i32.shl memory.fill"
                    )
                self.owned_ssas.add(ins.dst)
            elif op == "index":
                meta_d = dict(ins.region_meta)
                d_meta = meta_d.get("dim", "")
                if d_meta.isdigit():
                    arr_dim_c = f"i64.const {d_meta}"
                else:
                    if not self.fn or not self.fn.sizes:
                        unsupported(ins, "unsized array index")
                    arr_dim_c = param_env.get(d_meta, n_get)
                if meta_d.get("elem") == "u8":
                    bind_dst(ins.dst, f"{self.get_ssa(ins.args[0])} {self.get_ssa(ins.args[1])} {arr_dim_c} call $byte_addr i64.load8_u")
                else:
                    bind_dst(ins.dst, f"{self.get_ssa(ins.args[0])} {self.get_ssa(ins.args[1])} {arr_dim_c} call $index_addr i64.load")
            elif op == "cell_read":
                addr = self._cell_addr(loan_get, self.get_ssa(ins.args[0]), ins.imm)
                bind_dst(ins.dst, f"{addr} i64.load")
            elif op == "cell_write":
                addr = self._cell_addr(loan_get, self.get_ssa(ins.args[0]), ins.imm)
                code.append(f"{addr} {self.get_ssa(ins.args[1])} i64.store")
            elif op == "unop":
                a_c = self.get_ssa(ins.args[0])
                if ins.imm == "not":
                    bind_dst(ins.dst, f"{a_c} i64.eqz i64.extend_i32_u")
                else:
                    bind_dst(ins.dst, f"i64.const 0 {a_c} i64.sub call $fit_i32")
            elif op == "binop":
                a_c, b_c = self.get_ssa(ins.args[0]), self.get_ssa(ins.args[1])
                bop = ins.imm
                if bop == "and":
                    bind_dst(ins.dst, f"{a_c} i32.wrap_i64 if (result i64) {b_c} else i64.const 0 end")
                elif bop == "or":
                    bind_dst(ins.dst, f"{a_c} i32.wrap_i64 if (result i64) i64.const 1 else {b_c} end")
                elif bop in {"==", "!=", "<", "<=", ">", ">="}:
                    op_kind = dict(ins.region_meta).get("operand_kind", "u32")
                    bind_dst(ins.dst, f"{a_c} {b_c} {self.compare_op(bop, op_kind)} i64.extend_i32_u")
                elif ins.kind == "u64":
                    if bop in {"+", "-", "*"}:
                        helper = {"+": "$add_u64", "-": "$sub_u64", "*": "$mul_u64"}[bop]
                        bind_dst(ins.dst, f"{a_c} {b_c} call {helper}")
                    else:
                        w_ins = "i64.div_u" if bop == "/" else "i64.rem_u"
                        bind_dst(ins.dst, f"{a_c} {b_c} call $nz {w_ins}")
                else:
                    suffix = "_s" if self.base_numeric(ins.kind) == "i32" else "_u"
                    w_ins = {"+": "add", "-": "sub", "*": "mul", "/": "div" + suffix, "%": "rem" + suffix}[bop]
                    rhs = f"{b_c} call $nz" if bop in {"/", "%"} else b_c
                    bind_dst(ins.dst, f"{a_c} {rhs} i64.{w_ins} call $fit_{self.base_numeric(ins.kind)}")
            elif op == "builtin":
                from builtins_lib import wasm_builtin
                fake_args = tuple(
                    Expr("var", dict(ins.region_meta).get(f"arg{i}", "u32"), ins.at, a_ssa)
                    for i, a_ssa in enumerate(ins.args)
                )
                fake_e = Expr("builtin", ins.kind, ins.at, ins.imm, fake_args)
                ssa_env = {a_ssa: self.get_ssa(a_ssa) for a_ssa in ins.args}
                bind_dst(ins.dst, wasm_builtin(self, fake_e, ssa_env, False))
            elif op == "select":
                c_c, y_c, n_c = (self.get_ssa(a) for a in ins.args)
                bind_dst(ins.dst, f"{c_c} i32.wrap_i64 if (result i64) {y_c} else {n_c} end")
            elif op == "call":
                callee = self.lib.functions[ins.imm]
                actual = [self.get_ssa(a) for a in ins.args]
                if callee.sizes:
                    meta_d = dict(ins.region_meta)
                    callee_dim_map = {}
                    for idx_p, (_, pk) in enumerate(callee.params):
                        if pk.startswith("[") and not array_dim(pk).isdigit():
                            callee_dim_map[array_dim(pk)] = meta_d.get(f"arg_dim_{idx_p}", self.fn.size)
                    for c_sz in callee.sizes:
                        mapped_d = callee_dim_map[c_sz]
                        actual.append(f"i64.const {mapped_d}" if mapped_d.isdigit() else param_env[mapped_d])
                call_w = f"{' '.join(actual)} call $f{self.names.index(ins.imm)}".strip()
                bind_dst(ins.dst, call_w)
            elif op == "chain_region":
                prev, curr = self.temp(), self.temp()
                lid = self.label()
                code.append(f"{self.get_ssa(ins.args[0])} local.set {prev}")
                slot = self.ssa_slot(ins.dst)
                parts = [f"(block $c{lid} (result i64)"]
                for (cmp_s, op_kind), reg in zip(ins.region_meta, ins.regions, strict=True):
                    reg_c = self.emit_vir_seq(reg, param_env)
                    parts.append(
                        f"{reg_c} local.set {curr} local.get {prev} local.get {curr} "
                        f"{self.compare_op(cmp_s, op_kind)} i32.eqz if i64.const 0 br $c{lid} end "
                        f"local.get {curr} local.set {prev}"
                    )
                parts.append(f"i64.const 1) local.set {slot}")
                code.append("\n".join(parts))
            elif op == "if_region":
                c_c = self.get_ssa(ins.args[0])
                meta = dict(ins.region_meta)
                yes_c = self.emit_vir_seq(ins.regions[0], param_env)
                no_c = self.emit_vir_seq(ins.regions[1], param_env)
                if ins.kind == "unit":
                    code.append(f"{c_c} i32.wrap_i64 if\n{yes_c}\nelse\n{no_c}\nend")
                elif ins.kind == "never":
                    code.append(f"{c_c} i32.wrap_i64 if\n{yes_c}\nelse\n{no_c}\nend unreachable")
                else:
                    if meta.get("yes_kind") == "never":
                        yes_c = f"{yes_c}\nunreachable"
                    if meta.get("no_kind") == "never":
                        no_c = f"{no_c}\nunreachable"
                    slot = self.ssa_slot(ins.dst)
                    code.append(f"{c_c} i32.wrap_i64 if (result i64)\n{yes_c}\nelse\n{no_c}\nend local.set {slot}")
            elif op == "match_payload":
                bind_dst(ins.dst, self.get_ssa(ins.args[0]))
            elif op == "match_region":
                sig = "" if ins.kind in {"unit", "never"} else " (result i64)"
                tail = "unreachable"
                for reg, (arm_op, arm_info) in zip(reversed(ins.regions), reversed(ins.region_meta), strict=True):
                    variant_name, _, arm_k = arm_info.partition(":")
                    tag_num = 0 if arm_op == "ok" else self.tags.index(variant_name)
                    arm_c = self.emit_vir_seq(reg, param_env)
                    if sig and arm_k == "never":
                        arm_c = f"{arm_c}\nunreachable"
                    tail = (f"global.get $error i32.const {tag_num} i32.eq if{sig}\n"
                            f"i32.const 0 global.set $error\n{arm_c}\nelse\n{tail}\nend")
                if ins.kind == "unit":
                    code.append(tail)
                elif ins.kind == "never":
                    code.append(f"{tail}\nunreachable")
                else:
                    slot = self.ssa_slot(ins.dst)
                    code.append(f"{tail} local.set {slot}")
            elif op == "while_region":
                lid = self.label()
                cond_c = self.emit_vir_seq(ins.regions[0], param_env)
                body_c = self.emit_vir_seq(ins.regions[1], param_env)
                code.append(
                    f"(block $b{lid} (loop $l{lid} i64.const 1 call $charge\n"
                    f"{cond_c} i32.wrap_i64 i32.eqz br_if $b{lid}\n{body_c}\nbr $l{lid}))"
                )
            elif op == "gen_region":
                idx_slot = self.ssa_slot(ins.imm)
                dst_slot = self.ssa_slot(ins.dst)
                lid = self.label()
                cnt_c = self.get_ssa(ins.args[0])
                item_c = self.emit_vir_seq(ins.regions[0], param_env)
                if is_byte_arr(ins.kind):
                    loc = f"local.get {dst_slot} local.get {idx_slot} i64.add i32.wrap_i64"
                    alloc_fn = "$alloc_bytes"
                    store_op = "i64.store8"
                else:
                    loc = address(f"local.get {dst_slot}", f"local.get {idx_slot}")
                    alloc_fn = "$alloc"
                    store_op = "i64.store"
                code.append(
                    f"{cnt_c} call {alloc_fn} local.set {dst_slot} i64.const 0 local.set {idx_slot}\n"
                    f"(block $b{lid} (loop $l{lid} local.get {idx_slot} {cnt_c} i64.ge_u br_if $b{lid}\n"
                    f"i64.const 1 call $charge {loc}\n{item_c}\n{store_op}\n"
                    f"local.get {idx_slot} i64.const 1 i64.add local.set {idx_slot} br $l{lid}))"
                )
                self.owned_ssas.add(ins.dst)
            elif op == "sum_region":
                idx_slot = self.ssa_slot(ins.imm)
                acc_slot = self.ssa_slot(ins.dst)
                lid = self.label()
                cnt_c = self.get_ssa(ins.args[0])
                item_c = self.emit_vir_seq(ins.regions[0], param_env)
                code.append(
                    f"i64.const 0 local.set {acc_slot} i64.const 0 local.set {idx_slot}\n"
                    f"(block $b{lid} (loop $l{lid} local.get {idx_slot} {cnt_c} i64.ge_u br_if $b{lid}\n"
                    f"i64.const 1 call $charge local.get {acc_slot}\n{item_c}\ncall $add_u64 local.set {acc_slot}\n"
                    f"local.get {idx_slot} i64.const 1 i64.add local.set {idx_slot} br $l{lid}))"
                )
            elif op == "quant_region":
                q_op, _, idx_ssa = ins.imm.partition(":")
                idx_slot = self.ssa_slot(idx_ssa)
                end_slot = self.temp()
                acc_slot = self.ssa_slot(ins.dst)
                lid = self.label()
                pred_c = self.emit_vir_seq(ins.regions[0], param_env)
                stop = "i64.eqz" if q_op == "all" else "i32.wrap_i64"
                code.append(
                    f"i64.const {int(q_op == 'all')} local.set {acc_slot} "
                    f"{self.get_ssa(ins.args[0])} local.set {idx_slot} "
                    f"{self.get_ssa(ins.args[1])} local.set {end_slot}\n"
                    f"(block $b{lid} (loop $l{lid} local.get {idx_slot} local.get {end_slot} i64.ge_u br_if $b{lid}\n"
                    f"i64.const 1 call $charge\n{pred_c}\nlocal.tee {acc_slot} {stop} br_if $b{lid}\n"
                    f"local.get {idx_slot} i64.const 1 i64.add local.set {idx_slot} br $l{lid}))"
                )
            elif op == "yield_val":
                code.append(self.get_ssa(ins.args[0]))
            elif op == "tail_self_call":
                for arg_ssa, tmp_slot in zip(ins.args, self._tco_temps, strict=True):
                    code.append(f"{self.get_ssa(arg_ssa)} local.set {tmp_slot}")
                for idx_p, tmp_slot in enumerate(self._tco_temps):
                    code.append(f"local.get {tmp_slot} local.set $p{idx_p}")
                code.append(f"i32.const 0 global.set $error i64.const 1 call $charge br {self._tco_loop}")
            elif op == "return":
                if top_level and ins is instrs[-1] and not self._tco_loop:
                    code.append(self.get_ssa(ins.args[0]))
                else:
                    code.append(f"{self.get_ssa(ins.args[0])} return")
            else:
                unsupported(ins, f"VIR instruction {op}")
        return "\n".join(c for c in code if c)

    def compare_op(self, op, kind):
        ins = {"==": "eq", "!=": "ne", ">": "gt", ">=": "ge", "<": "lt", "<=": "le"}[op]
        if op not in ("==", "!="):
            ins += "_s" if self.base_numeric(kind) == "i32" else "_u"
        return f"i64.{ins}"

    def chain(self, e, env, rule):
        prev, curr = self.temp(), self.temp()
        lid = self.label()
        kind = e.args[0].kind
        parts = [f"{self.expr(e.args[0], env, rule)} local.set {prev} (block $c{lid} (result i64)"]
        for cmp, right in zip(e.value.split(), e.args[1:], strict=True):
            parts.append(f"local.get {prev} {self.expr(right, env, rule)} local.tee {curr} "
                         f"{self.compare_op(cmp, kind)} i32.eqz if i64.const 0 br $c{lid} end "
                         f"local.get {curr} local.set {prev}")
        parts.append("i64.const 1)")
        return " ".join(parts)

    def array_order(self, arr_code, limit_code, elem_kind):
        ptr, lim, i = self.temp(), self.temp(), self.temp()
        lid = self.label()
        gt = "i64.gt_s" if self.base_numeric(elem_kind) == "i32" else "i64.gt_u"
        if elem_kind == "u8":
            prev_load = f"local.get {ptr} local.get {i} i64.const 1 i64.sub i64.add i32.wrap_i64 i64.load8_u"
            curr_load = f"local.get {ptr} local.get {i} i64.add i32.wrap_i64 i64.load8_u"
        else:
            prev_load = f"{address(f'local.get {ptr}', f'local.get {i} i64.const 1 i64.sub')} i64.load"
            curr_load = f"{address(f'local.get {ptr}', f'local.get {i}')} i64.load"
        return (f"{arr_code} local.set {ptr} {limit_code} local.tee {lim} call $charge "
                f"i64.const 1 local.set {i} (block $b{lid} (result i64) (loop $l{lid} "
                f"local.get {i} local.get {lim} i64.ge_u if i64.const 1 br $b{lid} end "
                f"{prev_load} {curr_load} {gt} if i64.const 0 br $b{lid} end "
                f"local.get {i} i64.const 1 i64.add local.set {i} br $l{lid}) i64.const 1)")

    def expr(self, e, env, rule=False):
        """Lower pure contract/validation predicates (`pre` and `valid` rules)."""
        op, v, args = e.op, e.value, e.args

        def read(i):
            return self.expr(args[i], env, rule)

        if op == "var":
            return env[v]
        if op == "bool":
            return f"i64.const {int(v == 'true')}"
        if op == "int":
            if not -(2**63) <= int(v) < 2**64:
                unsupported(e, "wide predicate constant")
            return const_i64(v)
        if op == "none":
            return "i64.const 0"
        if op == "some":
            return f"{read(0)} call $box"
        if op in {"is_none", "is_some"}:
            cmp = "i64.eqz" if op == "is_none" else "i64.const 0 i64.ne"
            return f"{read(0)} {cmp} i64.extend_i32_u"
        if op == "when_some":
            slot = self.temp()
            body = self.expr(args[1], {**env, v: f"local.get {slot} i32.wrap_i64 i64.load"}, rule)
            return (f"{read(0)} local.tee {slot} i64.const 0 i64.ne "
                    f"if (result i64) {body} else i64.const 1 end")
        if op == "cast":
            return read(0)
        if op == "chain":
            return self.chain(e, env, rule)
        if op in {"==", "!=", ">", ">=", "<", "<="}:
            if rule and op == "==" and args[0].op == "+":
                x, y = args[0].args
                z = args[1]
                if all(t.op == "var" and t.kind in {"u8", "u32", "u64"} for t in (x, y, z)):
                    a, b, c = (env[t.value] for t in (x, y, z))
                    return (f"{a} {c} i64.le_u if (result i64) {c} {a} i64.sub {b} i64.eq "
                            "i64.extend_i32_u else i64.const 0 end")
            return f"{read(0)} {read(1)} {self.compare_op(op, args[0].kind)} i64.extend_i32_u"
        if op in {"and", "or", "=>"}:
            if op == "and":
                return f"{read(0)} i32.wrap_i64 if (result i64) {read(1)} else i64.const 0 end"
            if op == "or":
                return f"{read(0)} i32.wrap_i64 if (result i64) i64.const 1 else {read(1)} end"
            return f"{read(0)} i32.wrap_i64 if (result i64) {read(1)} else i64.const 1 end"
        if op == "not":
            return f"{read(0)} i64.eqz i64.extend_i32_u"
        if op == "get":
            fields = dict(self.lib.types[args[0].kind].fields)
            return address(read(0), f"i64.const {list(fields).index(v)}") + " i64.load"
        if op == "len":
            d_e = array_dim(args[0].kind)
            if d_e.isdigit():
                return f"{read(0)} drop i64.const {d_e}"
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized array length")
            return f"{read(0)} drop {env[self.fn.size]}"
        if op == "index":
            d_e = array_dim(args[0].kind)
            addr_op = "call $byte_addr i64.load8_u" if element(args[0].kind) == "u8" else "call $index_addr i64.load"
            if d_e.isdigit():
                return f"{read(0)} {read(1)} i64.const {d_e} {addr_op}"
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized array index")
            return f"{read(0)} {read(1)} {env[self.fn.size]} {addr_op}"
        if op == "sorted":
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized sorted predicate")
            return self.array_order(read(0), env[self.fn.size], element(args[0].kind))
        if op == "ordered":
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized ordered predicate")
            lim = self.temp()
            guard = (f"{read(1)} local.tee {lim} {env[self.fn.size]} i64.gt_u "
                     "if i32.const 2 call $fail end")
            return f"{guard} {self.array_order(read(0), f'local.get {lim}', element(args[0].kind))}"
        if op == "contains":
            if not self.fn or not self.fn.size:
                unsupported(e, "unsized contains predicate")
            ptr, needle, i = self.temp(), self.temp(), self.temp()
            lid = self.label()
            n = env[self.fn.size]
            if element(args[0].kind) == "u8":
                item = f"local.get {ptr} local.get {i} i64.add i32.wrap_i64 i64.load8_u"
            else:
                item = address(f"local.get {ptr}", f"local.get {i}") + " i64.load"
            return (f"{read(0)} local.set {ptr} {read(1)} local.set {needle} {n} call $charge "
                    f"i64.const 0 local.set {i} (block $b{lid} (result i64) (loop $l{lid} "
                    f"local.get {i} {n} i64.ge_u if i64.const 0 br $b{lid} end "
                    f"{item} local.get {needle} i64.eq if i64.const 1 br $b{lid} end "
                    f"local.get {i} i64.const 1 i64.add local.set {i} br $l{lid}) i64.const 0)")
        if op in {"all", "any"}:
            lo = read(0) if len(args) == 3 else "i64.const 0"
            hi = read(1) if len(args) == 3 else env[self.fn.size]
            i, end, acc = self.temp(), self.temp(), self.temp()
            lid = self.label()
            body = self.expr(args[-1], {**env, v: f"local.get {i}"}, rule)
            stop = "i64.eqz" if op == "all" else "i32.wrap_i64"
            return (f"i64.const {int(op == 'all')} local.set {acc} {lo} local.set {i} {hi} local.set {end} "
                    f"(block $b{lid} (loop $l{lid} local.get {i} local.get {end} i64.ge_u br_if $b{lid} "
                    f"i64.const 1 call $charge {body} local.tee {acc} {stop} br_if $b{lid} "
                    f"local.get {i} i64.const 1 i64.add local.set {i} br $l{lid})) local.get {acc}")
        if op == "neg" and rule:
            if args[0].kind == "i32" and args[0].op in {"var", "int", "get", "index", "cast"}:
                return f"i64.const 0 {read(0)} i64.sub"
            unsupported(e, "mathematical negation")
        if op == "builtin":
            from builtins_lib import wasm_builtin
            return wasm_builtin(self, e, env, rule)
        unsupported(e, f"mathematical validation operator {op}")

"""Value-semantic typed arenas (`Arena[T, Cap]` + `Id[T]`) with Z3-proved handle validity and Wasm execution."""

from dataclasses import dataclass, replace

from core_check import validate, validate_rule
from core_ir import Domain
from domain_core import Checker, typed_domain
from domain_library import SHARED, function as parse_domain_fn
from domain_proof import Proof, verify as verify_domain_fn
from domain_run import Machine
from library_io import read
from one_wasm import Image
from parser import parse
from tree import At, Diagnostic


@dataclass(frozen=True)
class ArenaSpec:
    arena_name: str
    handle_name: str
    node_type: str
    capacity: int


class ArenaCatalogue:
    """Synthesizes and proves typed value-semantic arenas + nominal `Id[Node]` handles in One Core and Wasm."""

    def __init__(self, types_source: str = ""):
        self.types: dict[str, Domain] = {}
        for node in parse(read(SHARED), fragment="types", domain=True).children:
            t = typed_domain(node, self.types)
            validate_rule(t, self.types)
            self.types[t.name] = t

        if "ArenaError" not in self.types:
            t_err = typed_domain(parse("type ArenaError = arena_full", fragment="types", domain=True).children[0],
                                 self.types)
            self.types["ArenaError"] = t_err

        if types_source.strip():
            for node in parse(types_source, fragment="types", domain=True).children:
                t = typed_domain(node, self.types)
                validate_rule(t, self.types)
                Proof(self.types, 5000).check_type(t)
                self.types[t.name] = t

        self.arenas: dict[str, ArenaSpec] = {}
        self.functions: dict[str, object] = {}
        self.headers: dict[str, object] = {}
        self.records: dict[str, dict] = {}
        self.snapshot = "arena-cat"

    def declare_arena(self, arena_name: str, handle_name: str, node_type: str, capacity: int) -> ArenaSpec:
        """Declare `cap ArenaName` + nominal `type HandleName = u32 valid it < capacity` with verified primitives!"""
        if not 1 <= capacity <= 8:
            raise Diagnostic("LIMIT", At(1, 1), "One Core capability arena capacity must be 1..8")
        if node_type not in self.types or not self.types[node_type].fields:
            raise Diagnostic("TYPE", At(1, 1), f"arena node type {node_type} must be a declared record type")
        if handle_name in self.types or arena_name in self.types:
            raise Diagnostic("NAME", At(1, 1), f"duplicate arena or handle name {arena_name} / {handle_name}")

        # Nominal handle `type IdNode = u32 valid it < capacity` prevents cross-arena handle confusion!
        # And internal arena slot tracks `(used: u32, payload fields...)` so `id < arena.slots[0].used` is a
        # Z3-checked precondition on every `get` and `set`!
        node_dom = self.types[node_type]
        slot_name = f"{arena_name}Slot"
        slot_fields = [("used", "u32"), *node_dom.fields]
        slot_s = ", ".join(f"{k}: {v}" for k, v in slot_fields)
        decls = (
            f"type {handle_name} = u32 valid it < {capacity}\n"
            f"type {slot_name} = {{{slot_s}}} valid used <= {capacity}\n"
            f"cap {arena_name} model slots: [{capacity}]{slot_name}\n"
        )
        for ast_n in parse(decls, fragment="types", domain=True).children:
            t = typed_domain(ast_n, self.types)
            validate_rule(t, self.types)
            if not t.size:
                Proof(self.types, 5000).check_type(t)
            self.types[t.name] = t

        spec = ArenaSpec(arena_name, handle_name, node_type, capacity)
        self.arenas[arena_name] = spec

        # Synthesize and prove `len`, `get`, `set`, and `alloc` operations for this specific typed arena!
        low = arena_name.lower()
        proj_pairs = ", ".join(f"{k}: a.slots[u32(id)].{k}" for k, _ in node_dom.fields)
        post_eqs = " and ".join(f"r.{k} == a.slots[u32(id)].{k}" for k, _ in node_dom.fields)

        self.compile_function(
            f"fn {low}_len(a: &read {arena_name}) -> r: u32\n"
            f"  post r == a.slots[0].used and r <= {capacity}\n"
            f"{{\n  a.slots[0].used\n}}\n"
        )
        self.compile_function(
            f"fn {low}_get(a: &read {arena_name}, id: {handle_name}) -> r: {node_type}\n"
            f"  pre u32(id) < a.slots[0].used\n"
            f"  post {post_eqs}\n"
            f"{{\n  {{{proj_pairs}}}\n}}\n"
        )

        changes_set = ", ".join(f"a.slots[u32(id)].{k}" for k, _ in node_dom.fields)
        writes_set = "\n".join(f"  a.slots[u32(id)].{k} = val.{k};" for k, _ in node_dom.fields)
        post_set = "\n".join(f"  post a.slots[u32(id)].{k} == val.{k}" for k, _ in node_dom.fields)
        self.compile_function(
            f"fn {low}_set(a: &{arena_name}, id: {handle_name}, val: {node_type}) -> r: {handle_name}\n"
            f"  pre u32(id) < a.slots[0].used\n"
            f"  changes {changes_set}\n"
            f"{post_set}\n"
            f"  post u32(r) == u32(id)\n"
            f"{{\n{writes_set}\n  id\n}}\n"
        )

        # `alloc`: checks `a.slots[0].used < capacity`, writes into the freshly allocated slot, increments `used`
        # monotonically (`a.slots[0].used == old(a.slots[0].used) + 1`), and returns `ok(HandleName(idx))`!
        all_slot_changes = ["a.slots[0].used"] + [
            f"a.slots[{idx}].{k}" for idx in range(capacity) for k, _ in node_dom.fields
        ]
        branches = []
        for idx in range(capacity):
            w_lines = [f"a.slots[{idx}].{k} = val.{k};" for k, _ in node_dom.fields]
            w_lines.append(f"a.slots[0].used = {idx + 1};")
            w_lines.append(f"ok({handle_name}({idx}))")
            branches.append((idx, "{ " + " ".join(w_lines) + " }"))

        def build_alloc_if(pos: int) -> str:
            idx, blk = branches[pos]
            if pos == capacity - 1:
                return f"if cur == {idx} {blk} else {{ err(arena_full) }}"
            return f"if cur == {idx} {blk} else {{ {build_alloc_if(pos + 1)} }}"

        slot_post_clauses = []
        for slot_i in range(capacity):
            eq_fields = " and ".join(f"a.slots[{slot_i}].{k} == val.{k}" for k, _ in node_dom.fields)
            slot_post_clauses.append(
                f"  post r is ok(h) => (u32(h) == {slot_i} => ({eq_fields}))"
            )
        preserve_posts = []
        for prev_i in range(capacity):
            same_prev = " and ".join(
                f"a.slots[{prev_i}].{k} == old(a.slots[{prev_i}].{k})" for k, _ in node_dom.fields
            )
            preserve_posts.append(f"  post {prev_i} < old(a.slots[0].used) => ({same_prev})")

        self.compile_function(
            f"fn {low}_alloc(a: &{arena_name}, val: {node_type}) -> r: {handle_name} ! ArenaError\n"
            f"  changes {', '.join(all_slot_changes)}\n"
            f"  post r is err(arena_full) == (old(a.slots[0].used) >= {capacity})\n"
            f"  post r is err(arena_full) => a.slots[0].used == old(a.slots[0].used)\n"
            f"  post r is ok(h) => u32(h) == old(a.slots[0].used) and a.slots[0].used == old(a.slots[0].used) + 1\n"
            + "\n".join(slot_post_clauses) + "\n"
            + "\n".join(preserve_posts)
            + f"\n{{\n  let cur: u32 = a.slots[0].used;\n  {build_alloc_if(0)}\n}}\n"
        )
        return spec

    def empty_state(self, arena_name: str, default_node: dict) -> dict:
        spec = self.arenas[arena_name]
        row = {"used": 0, **default_node}
        return {"slots": [dict(row) for _ in range(spec.capacity)]}

    def compile_function(self, source: str) -> object:
        node = parse_domain_fn(source, body=True)
        chk = Checker(self.types, self.headers)
        fn = chk.function(node)
        used = {k: self.headers[k] for k in chk.calls}
        validate(fn, self.types, used)
        verify_domain_fn(fn, self.types, used, 5000, implementations=self.functions)
        self.functions[fn.name] = fn
        self.headers[fn.name] = replace(fn, body=None)
        self.records[fn.name] = {"replacement": None}
        return fn

    def run(self, fn_name: str, inputs: dict, *, wasm: bool = False):
        fn = self.functions[fn_name]
        if wasm and not fn.loan:
            return Image(self, fn_name).run(inputs)
        m = Machine(self.types, self.functions)
        ans = m.run(fn, inputs)
        if fn.loan and not fn.loan[1].startswith("&read "):
            return ans, m.state
        return ans

"""Verify a closed program, assemble its Wasm and run the native reference host."""

from hashlib import sha256
import json
import struct
import sys

import wasmtime
import z3

from discovery import digest, revision
from execute import check_links, execute
from impl_verify import verify
from library import declaration
from library_io import distinct, load, read
from lower_program import lower
from parser import parse
from runtime import Execution, Some
from spec_logic import Inconclusive
from tree import At, Diagnostic
from wasm_emit import CAPACITY, ERRORS, Module, NONE, STRIDE


def closure(root, links):
    """Only the validated, reachable graph is part of a module."""
    check_links(root, links)
    programs = {root.contract.name: root}

    def visit(program):
        for spec in sorted(program.imports, key=lambda s: s.name):
            if spec.name not in programs:
                programs[spec.name] = links[spec.name]
                visit(links[spec.name])

    visit(root)
    return list(programs.values())


def layout(spec):
    return dict(version=1, name=spec.name, params=[[p.name, p.type] for p in spec.params],
                result=spec.result.type, capacity=CAPACITY, none=NONE, errors=ERRORS)


def assemble(programs, *, proven_calls=False):
    wat = Module(programs, proven_calls=proven_calls).emit()
    # A custom section describes the JSON boundary for the browser loader.
    # Encode bytes rather than interpolating any untrusted text as WAT.
    abi = json.dumps(layout(programs[0].contract), separators=(",", ":")).encode()
    escaped = "".join(f"\\{b:02x}" for b in abi)
    wat = wat[:-1] + f'(@custom "daj.abi" "{escaped}")\n)'
    return bytes(wasmtime.wat2wasm(wat))


def array_format(kind, n):
    return f"<{n}" + ("i" if kind.endswith("i32") else "I")


class Image:
    """An assembled program. Reuse native machine code, isolate each invocation."""

    def __init__(self, programs, *, proven_calls=False):
        self.program = programs[0]
        self.links = {p.contract.name: p for p in programs[1:]}
        self.omitted = {name: len(p.contract.pre) for name, p in self.links.items()
                        if proven_calls and p.contract.pre}
        self.binary = assemble(programs, proven_calls=proven_calls)
        self.digest = sha256(self.binary).hexdigest()
        self.engine = wasmtime.Engine()
        self.native = wasmtime.Module(self.engine, self.binary)
        if self.native.imports:
            raise Diagnostic("WASM", self.program.contract.at, "unexpected Wasm import")

    def run(self, inputs):
        spec = self.program.contract
        if type(inputs) is not dict or inputs.keys() != {p.name for p in spec.params}:
            raise Diagnostic("INPUT", spec.at, "expected exactly the parameter names")
        store = wasmtime.Store(self.engine)
        exports = wasmtime.Instance(store, self.native, []).exports(store)
        memory = exports["memory"]
        budget = Execution({}, 1_000_000)
        sizes, scalars, offset = {}, [], 0
        for p in spec.params:
            raw = inputs[p.name]
            if type(raw) is list and len(raw) > CAPACITY:
                raise Diagnostic("INPUT", p.at, f"Wasm arrays are limited to {CAPACITY} elements")
            value = budget.input(p, p.type, raw, sizes)
            if isinstance(value, tuple):
                if value:
                    memory.write(store, struct.pack(array_format(p.type, len(value)), *value), offset)
                offset += STRIDE
            else:
                if isinstance(value, Some):
                    value = value.value
                scalars.append(NONE if value is None else int(value))
        n = sizes[spec.size.name] if spec.size else 0
        try:
            result = exports["run"](store, n, *scalars)
        except wasmtime.Trap as exc:
            index = exports["error"].value(store)
            code = ERRORS[index] if 0 <= index < len(ERRORS) else "WASM"
            raise Diagnostic(code, spec.at, f"Wasm stopped in {spec.name} ({code})") from exc
        kind = spec.result.type
        if kind.startswith("["):
            if result < 0 or result % STRIDE or result + STRIDE > memory.data_len(store):
                raise Diagnostic("WASM", spec.at, "invalid result slot")
            raw = memory.read(store, result, result + n * 4)
            result = list(struct.unpack(array_format(kind, n), raw))
        elif kind.startswith("?"):
            result = None if result == NONE else {"some": result}
        elif kind == "bool" and result in (0, 1):
            result = bool(result)
        try:
            budget.input(spec.result, kind, result, sizes)
        except Diagnostic as exc:
            raise Diagnostic("WASM", spec.at, f"invalid {kind} result") from exc
        return result

    def reference(self, inputs):
        return execute(self.program, inputs, links=self.links, fuel=5_000_000)

    def report(self):
        # Different proof annotations can yield identical instructions.
        # Identify the exact checked graph separately from the binary.
        graph = {self.program.contract.name: revision(self.program)}
        graph.update({name: revision(p) for name, p in self.links.items()})
        return dict(name=self.program.contract.name, contract=revision(self.program.contract),
                    core_graph=digest(graph), linked=list(self.links), omitted_preconditions=self.omitted,
                    bytes=len(self.binary), sha256=self.digest)


def build(source, approved, *, library=None, timeout_ms=15000, keep_checks=False):
    module = parse(source)
    spec = declaration(approved)
    return build_module(module, spec, library=library, timeout_ms=timeout_ms, keep_checks=keep_checks)


def build_module(module, spec, *, library=None, timeout_ms=15000, keep_checks=False):
    if library is None:
        root, links = lower(module), {}
        proof = verify(root, spec, timeout_ms=timeout_ms)
    else:
        root, links, proof = library.link(module, spec, timeout_ms=timeout_ms)
    if proof["status"] != "verified":
        issue = proof.get("issue", {})
        at = At(issue.get("line", 1), issue.get("column", 1))
        code = "UNKNOWN" if proof["status"] == "open" else issue.get("code", "REJECTED")
        error = Diagnostic(code, at, f"Cannot compile {spec.name}. " + issue.get("message", "Incomplete proof"))
        if "state" in issue:
            error.witness = issue["state"]
        raise error
    programs = closure(root, links)
    # Verification discharges CALL_PRE on every edge. Only the exact
    # linked graph just checked may use this rule.
    image = Image(programs, proven_calls=not keep_checks)
    sample = proof["replayed"]
    if image.run(sample) != image.reference(sample):
        raise Diagnostic("WASM", spec.at, "compiled code disagrees with Core on the proof sample")
    return image


def command(args):
    if args.out.exists():
        raise FileExistsError(args.out)
    try:
        image = build(read(args.path), read(args.against), timeout_ms=args.timeout_ms,
                      keep_checks=args.keep_checks,
                      library=load(args.library) if args.library else None)
        report = dict(image.report(), out=str(args.out))
        if args.inputs:
            report["result"] = image.run(json.loads(read(args.inputs), object_pairs_hook=distinct))
        with args.out.open("xb") as f:
            f.write(image.binary)
    except (wasmtime.WasmtimeError, Inconclusive, z3.Z3Exception) as exc:
        print(f"Wasm build incomplete. {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0

"""Local, source-backed catalogue for the validated-data subset. No publication API."""

from dataclasses import replace
import json
from pathlib import Path
import tomllib
from typing import NamedTuple
from types import MappingProxyType

import z3

from discovery import digest, revision
from core_check import validate, validate_rule
from domain_core import Checker, require, type_name, typed_domain, variants, walk
from domain_proof import Proof, Result, verify
from domain_run import Machine
from library_io import distinct, read, review_entry
from parser import parse
from spec_logic import Inconclusive
from tree import At, Diagnostic


SHARED = Path(__file__).parent / "catalogue" / "core.daj"


class ArraySource(NamedTuple):
    spec: str
    body: str


def array_leaf(source, header, timeout_ms):
    """Re-prove a closed pure leaf and require an identical One Core interface."""
    from core_import import migrate
    from impl_verify import verify as verify_array
    from lower_contract import lower as contract
    from lower_program import lower

    program = lower(parse(source.body))
    fn = migrate(program)
    require(fn, fn.size, "the array proof profile requires a sized function", "UNSUPPORTED")
    require(header, replace(fn, body=None) == header, "array and One Core declarations differ", "FIXED")
    proof = verify_array(program, contract(parse(source.spec)), timeout_ms=timeout_ms)
    if proof["status"] != "verified":
        issue = proof.get("issue", {})
        raise Diagnostic("UNKNOWN" if proof["status"] == "open" else issue.get("code", "REJECTED"),
                         header.at, issue.get("message", "incomplete array proof"))
    sample = proof["replayed"]
    Machine({}, {}).run(fn, sample)
    return fn, dict(status="verified", guaranteed=True, checks=sum(proof["checks"].values()),
                    sample=sample, solver_profile="array")


def function(text, *, body=False):
    module = parse(text, domain=True)
    require(module, len(module.children) == 1 and module.children[0].tag == "fn",
            "expected one domain function", "FIXED")
    fn, = module.children
    require(fn, (fn.children[-1].tag == "block") == body,
            "expected an implementation" if body else "expected a standalone declaration", "FIXED")
    return fn


def shape(fn):
    def shape_of(t):
        return "[]" + t.partition("]")[2] if t.startswith("[") else t
    return tuple(shape_of(t) for _, t in fn.params), shape_of(fn.kind.split("!")[0])


def key_position(fn):
    return list(dict(fn.params)).index(fn.idempotent) if fn.idempotent else None


def compare(types, wanted, candidate, timeout_ms):
    """Prove a positional call, including the success injection into a checked result."""
    if shape(wanted) != shape(candidate):
        return dict(status="different types")
    if (bool(wanted.atomic) != bool(candidate.atomic) or key_position(wanted) != key_position(candidate)
            or (wanted.idempotent == "" and candidate.idempotent != "")):
        return dict(status="incompatible", gap="operation properties")
    errors = set(variants(types, candidate.kind)) - set(variants(types, wanted.kind))
    if errors:
        return dict(status="incompatible", extra_errors=sorted(errors))
    proof = Proof(types, timeout_ms)
    lift = "!" in wanted.kind and "!" not in candidate.kind
    try:
        proof.start(wanted)
        result = proof.call(candidate, candidate, list(proof.inputs.values()), True)
        proof.compared = result
        proof.finish(True, Result(z3.IntVal(0), result) if lift else result)
        return dict(status="compatible", wrap_ok=lift)
    except Diagnostic as issue:
        if issue.code in {"CALL_PRE", "POSTCONDITION", "FRAME"}:
            inputs = issue.witness
            other = dict(zip(dict(candidate.params), inputs.values(), strict=True))
            runtime = Machine(types, {})
            try:
                runtime.enter(wanted, inputs)
                wanted_frame = runtime.frame
                if issue.code == "CALL_PRE":
                    try:
                        runtime.enter(candidate, other)
                    except Diagnostic as fault:
                        if fault.code == "PRECONDITION":
                            return dict(status="incompatible", inputs=inputs, gap="precondition")
                else:
                    runtime.enter(candidate, other)
                    if issue.code == "FRAME":
                        extra = sorted(runtime.frame - wanted_frame)
                        if extra:
                            return dict(status="incompatible", inputs=inputs, gap="frame", extra=extra)
                        return dict(status="open", reason=issue.message)
                    if candidate.loan:
                        runtime.state = issue.after
                    runtime.finish(candidate, other, issue.answer)
                    answer = {"ok": issue.answer} if lift else issue.answer
                    runtime.enter(wanted, inputs)
                    if wanted.loan:
                        runtime.state = issue.after
                    try:
                        runtime.finish(wanted, inputs, answer)
                    except Diagnostic as fault:
                        if fault.code == "POSTCONDITION":
                            return dict(status="incompatible", inputs=inputs, result=answer, gap="postcondition",
                                        **({"after": issue.after} if wanted.loan else {}))
            except Diagnostic:
                pass
        return dict(status="open", reason=issue.message)
    except Inconclusive as exc:
        return dict(status="open", reason=str(exc))


class Catalogue:
    def __init__(self, declarations, sources, decisions, *, timeout_ms=5000, pure=None, previous=None):
        from unified import admit, connect
        self.pure = pure
        evidence = {}
        self.types, self.functions, self.records = {}, {}, {}
        self.timeout_ms = timeout_ms
        self.raw = sources
        for shared, source in [(True, read(SHARED)), (False, declarations)]:
            nodes = parse(source, fragment="types", domain=True).children
            lines = source.splitlines()
            for index, node in enumerate(nodes):
                if node.tag == "provider":
                    model = self.types.get(node.value)
                    require(node, model and model.size and not model.transactional,
                            "@transactional spec needs one existing store model", "ATOMIC")
                    require(node, model.fields[0][0] not in {"audit", "receipts"},
                            "audit and receipts belong to the transaction provider", "ATOMIC")
                    record = self.records[node.value]
                    self.types[node.value] = replace(model, transactional=True)
                    record.update(transactional=True, spec=record["spec"] + "\n@transactional spec " + node.value,
                                  revision=digest([revision(self.types[node.value]), record["imports"]]))
                    continue
                t = typed_domain(node, self.types)
                validate_rule(t, self.types)
                review = dict(decision="core") if shared else review_entry(t.name, decisions.get(t.name))
                Proof(self.types, timeout_ms).check_type(t)
                similar = [k for k, prior in self.types.items() if replace(prior, name=t.name) == t]
                imports = {v: self.records[v]["revision"] for _, kind in t.fields
                           if (v := kind.removeprefix("?")) in self.types}
                self.types[t.name] = t
                stop = nodes[index + 1].at.line - 1 if index + 1 < len(nodes) else len(lines)
                spec = "\n".join(lines[node.at.line - 1:stop]).strip()
                self.records[t.name] = dict(category="capability" if t.size else "type", spec=spec, review=review,
                                            imports=imports, same_representation_and_rule=similar,
                                            revision=digest([revision(t), imports]))
        headers, bodies = {}, {}
        if pure:
            connect(self, pure, headers)
        for name, (spec, source) in sources.items():
            node = function(spec)
            require(node, name not in self.records, f"duplicate entry {name}", "NAME")
            require(node, node.value == name, "name differs from approved declaration", "FIXED")
            headers[name] = Checker(self.types, {}).function(node)
            validate(headers[name], self.types, {}, declaration=True)
            bodies[name] = function(source, body=True)
            require(node, replace(bodies[name], children=bodies[name].children[:-1]) == node,
                    f"{name} changed its approved declaration", "FIXED")
        active = set()

        def register(name):
            if name in self.functions:
                return
            node = bodies[name]
            require(node, name not in active, f"recursive dependency on {name}", "CYCLE")
            active.add(name)
            review = review_entry(name, decisions.get(name), component=True)
            checker = Checker(self.types, headers)
            array = isinstance(sources[name], ArraySource)
            if array:
                fn, proof = array_leaf(sources[name], headers[name], timeout_ms)
            else:
                fn = checker.function(node)
            require(node, replace(fn, body=None) == headers[name], "contract mismatch", "FIXED")
            for target in sorted(checker.calls):
                register(target)
            for root in (*fn.pre, *fn.post, fn.body):
                for expr in walk(root):
                    if (expr.op in {"var", "let", "mut", "ok", "when_ok", "when_some", "all", "any", "gen", "sum"}
                            and expr.value in checker.calls):
                        raise Diagnostic("NAME", expr.at, f"binding shadows imported {expr.value}")
            if checker.calls.intersection({*dict(fn.params), fn.result, fn.size}):
                raise Diagnostic("NAME", node.at, "import shadows a parameter or result")
            validate(fn, self.types, {k: headers[k] for k in checker.calls}, legacy=array)
            links = {k: self.records[k]["revision"] for k in sorted(checker.calls)}
            uses = {fn.kind, *(k for _, k in fn.params)}
            for root in (*fn.pre, *fn.post, fn.body):
                uses.update(e.kind for e in walk(root))
            pins = {k: self.records[k]["revision"] for t in uses for part in type_name(t).split("!")
                    if (k := part.split("]")[-1].removeprefix("?")) in self.types}
            key = digest([revision(fn), pins, links, array])
            reused = False
            try:
                if not array and previous and key in previous._evidence:
                    proof = json.loads(previous._evidence[key])
                    Machine(self.types, self.functions).run(fn, proof["sample"])
                    reused = True
                elif not array:
                    proof = verify(fn, self.types, {k: headers[k] for k in checker.calls}, timeout_ms,
                                   implementations=self.functions)
            except Diagnostic as exc:
                exc.message = f"{name}: {exc.message}"
                raise
            evidence[key] = json.dumps(proof)
            self.records[name] = dict(category="function", review=review, imports=links, types=pins,
                                      proof_key=key, proof="reused" if reused else "checked",
                                      revision=digest([revision(fn), pins, links]),
                                      **proof)
            self.functions[name] = fn
            active.remove(name)

        for name in sorted(sources):
            register(name)
        extra = set(decisions) - {k for k, v in self.records.items()
                                  if v["review"]["decision"] != "core" and v.get("profile") != "pure"}
        if extra:
            raise Diagnostic("REVIEW", At(1, 1), f"stale review entries {sorted(extra)}")
        # Type fields and calls point only to earlier verified entries. Surface
        # the entire private dependency chain even for a proposed candidate.
        for record in self.records.values():
            private = set()
            for dep in (*record["imports"], *record.get("types", {})):
                parent = self.records[dep]
                private.update(parent["private_dependencies"])
                if parent["review"]["decision"] == "private":
                    private.add(dep)
            record["private_dependencies"] = sorted(private)
            if private and record["review"]["decision"] == "candidate":
                record["review_warning"] = "Keep this local. Review the private dependencies before proposing reuse."
        admit(self, previous)
        self._evidence = MappingProxyType(evidence)
        self.code_snapshot = digest({k: r["revision"] for k, r in self.records.items()})
        # Retain the v1 store identity when there are no retired names.
        self.snapshot = digest({k: [r["revision"], r["review"]] + ([r["replacement"]] if r.get("replacement") else [])
                                for k, r in self.records.items()})

    @staticmethod
    def sources(path, *, ancestors=()):
        path = path.resolve()
        if path in ancestors or len(ancestors) >= 32:
            raise Diagnostic("CYCLE", At(1, 1), "repeated or excessively deep catalogue base")
        data = tomllib.loads(read(path))
        parent = data.pop("base", None)
        if (set(data) != {"types", "review", "component"} or not isinstance(data["review"], dict)
                or not isinstance(data["component"], list)):
            raise ValueError("expected types, review and component entries")
        types, sources, reviews = (Catalogue.sources(path.parent / parent, ancestors=(*ancestors, path))
                                   if parent else ("", {}, {}))
        if reviews.keys() & data["review"].keys():
            raise ValueError("local decisions cannot override a base review")
        reviews.update(data["review"])
        for row in data["component"]:
            if not isinstance(row, dict):
                raise ValueError("expected a component table")
            array = row.get("proof") == "array"
            if array:
                del row["proof"]
            if set(row) != {"spec", "body"}:
                raise ValueError("expected spec and body")
            spec = read(path.parent / row["spec"])
            node = function(spec)
            require(node, node.value not in sources, f"duplicate function {node.value}", "NAME")
            body = read(path.parent / row["body"])
            sources[node.value] = ArraySource(spec, body) if array else (spec, body)
        return types + read(path.parent / data["types"]) + "\n", sources, reviews

    @classmethod
    def load(cls, path, *, override=None, timeout_ms=5000, pure=None, previous=None):
        declarations, sources, reviews = cls.sources(path)
        if override:
            name, body = override
            prior = sources[name]
            sources[name] = ArraySource(prior.spec, body) if isinstance(prior, ArraySource) else (prior[0], body)
        return cls(declarations, sources, reviews, timeout_ms=timeout_ms, pure=pure, previous=previous)

    def run(self, name, inputs):
        machine = Machine(self.types, self.functions)
        fn = self.functions[name]
        if target := self.records[name]["replacement"]:
            raise Diagnostic("DEPRECATED", fn.at, f"{name} is deprecated. Use {target}.")
        require(fn, not fn.atomic, "invoke a transaction through the store protocol", "ATOMIC")
        result = machine.run(fn, inputs)
        if fn.loan:
            return dict(result=result, state={fn.loan[0]: machine.state})
        return result

    def find(self, spec):
        if self.pure or any(row.get("replacement") for row in self.records.values()):
            from unified import discover
            return discover(self, spec)
        wanted = Checker(self.types, {}).function(function(spec))
        validate(wanted, self.types, {}, declaration=True)
        return [dict(name=k, **compare(self.types, wanted, fn, self.timeout_ms))
                for k, fn in self.functions.items() if shape(wanted) == shape(fn)]


def command(args):
    if bool(args.run) != bool(args.inputs) or bool(args.replace) != bool(args.body):
        raise ValueError("pair --run with --inputs and --replace with --body")
    try:
        override = (args.replace, read(args.body)) if args.replace else None
        from library_io import load
        from unified import discover, index
        pure = load(args.library) if args.library else None
        prior = None
        for path in args.previous:
            prior = Catalogue.load(path, pure=pure, previous=prior)
        library = Catalogue.load(args.path, override=override, pure=pure, previous=prior)
        code = 0
        if args.run:
            result = library.run(args.run, json.loads(read(args.inputs), object_pairs_hook=distinct))
        elif args.index:
            result = index(library)
        elif args.find:
            result = discover(library, read(args.find))
            if not any(row["status"] == "compatible" and not row.get("replacement") for row in result):
                code = 2 if any(row["status"] == "open" for row in result) else 1
        elif args.show:
            result = library.records[args.show].copy()
            if args.show in library.raw:
                result["spec"] = library.raw[args.show][0]
        else:
            result = dict(snapshot=library.snapshot, entries=library.records)
        print(json.dumps(result, indent=2))
        return code
    except (Inconclusive, z3.Z3Exception) as exc:
        raise Diagnostic("UNKNOWN", At(1, 1), str(exc)) from exc

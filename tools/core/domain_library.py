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
from core_ir import element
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


def _call_components(calls):
    """Iterative Tarjan traversal in callee-first order, including recursion."""
    index, low = {}, {}
    stack, active = [], set()

    def enter(name):
        index[name] = low[name] = len(index)
        active.add(name)
        stack.append(name)
        return name, iter(calls[name])

    for root in sorted(calls):
        if root in index:
            continue
        pending = [enter(root)]
        while pending:
            name, edges = pending[-1]
            target = next(edges, None)
            if target is not None:
                if target not in index:
                    pending.append(enter(target))
                elif target in active:
                    low[name] = min(low[name], index[target])
                continue
            pending.pop()
            if pending:
                parent = pending[-1][0]
                low[parent] = min(low[parent], low[name])
            if low[name] == index[name]:
                component = []
                while True:
                    member = stack.pop()
                    active.remove(member)
                    component.append(member)
                    if member == name:
                        break
                yield tuple(sorted(component))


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
    def __init__(self, declarations, sources, decisions, *, timeout_ms=5000, pure=None, previous=None,
                 module_name="main", base_catalogue=None, draft=False, lemmas_ast=(), fn_owners=None,
                 extra_synthesized=(), cache_dir=None, proof_cache=None, tier1=False,
                 linked_modules=(), imports_used=()):
        from core_ir import is_self_tail_recursive
        from domain_proof import MAX_SAFE_STACK_DEPTH
        from planes import infer_function_plane
        from unified import admit, connect
        from unified_frontend import (
            UnifiedContext,
            infer_simple_recursion_measures,
            register_adt_node,
            register_arena_node,
            register_buf_node,
            register_lemma_node,
            register_opaque_node,
            register_refine_node,
            register_symmap_node,
        )
        from host_grants import GrantRequest

        self.pure = pure
        self.draft = draft
        self.tier1 = bool(tier1)
        if proof_cache is None and cache_dir is not None:
            from proof_cache import ProofCache
            proof_cache = ProofCache(Path(cache_dir))
        self.proof_cache = proof_cache
        prior_mods = list(getattr(base_catalogue, "linked_modules", ())) if base_catalogue is not None else []
        for lm in linked_modules:
            if lm not in prior_mods:
                prior_mods.append(lm)
        if module_name and module_name not in prior_mods:
            prior_mods.append(module_name)
        self.linked_modules = tuple(prior_mods)
        self.imports_used = tuple(imports_used)
        self.ctx = (
            base_catalogue.ctx.clone(module_name=module_name)
            if base_catalogue is not None
            else UnifiedContext(module_name=module_name)
        )
        if extra_synthesized:
            self.ctx.synthesized_entries.update(extra_synthesized)
        evidence = {}
        self.types = dict(base_catalogue.types) if base_catalogue is not None else {}
        self.functions = dict(base_catalogue.functions) if base_catalogue is not None else {}
        self.records = {k: dict(v) for k, v in base_catalogue.records.items()} if base_catalogue is not None else {}
        self.timeout_ms = timeout_ms
        self.raw = {**(base_catalogue.raw if base_catalogue is not None else {}), **sources}
        synthesized_headers = {
            k: replace(f, body=None)
            for k, f in (base_catalogue.functions.items() if base_catalogue is not None else ())
        }

        def _record_type(t, spec_text, *, is_shared: bool):
            review = (
                dict(decision="core")
                if (is_shared or t.name in self.ctx.synthesized_entries)
                else review_entry(t.name, decisions.get(t.name))
            )
            similar = [k for k, prior in self.types.items() if replace(prior, name=t.name) == t]
            imports = {
                v: self.records[v]["revision"]
                for _, kind in t.fields
                if (v := (element(kind) if kind.startswith("[") else kind).removeprefix("?")) in self.types
                and v in self.records
            }
            self.types[t.name] = t
            self.records[t.name] = dict(
                category="capability" if t.size else "type",
                spec=spec_text,
                review=review,
                imports=imports,
                same_representation_and_rule=similar,
                revision=digest([revision(t), imports]),
            )

        type_batches = declarations if isinstance(declarations, list) else [(module_name, declarations)]
        init_batches = ([] if base_catalogue is not None else [(True, "core", read(SHARED))]) + [
            (False, m, s) for m, s in type_batches
        ]
        pending_derives: list[tuple] = []
        for shared, mod_owner, source in init_batches:
            prev_mod = self.ctx.module_name
            self.ctx.module_name = mod_owner
            nodes = parse(source, fragment="types", domain=True).children
            lines = source.splitlines()
            for index, node in enumerate(nodes):
                stop = nodes[index + 1].at.line - 1 if index + 1 < len(nodes) else len(lines)
                spec = "\n".join(lines[node.at.line - 1:stop]).strip()
                if node.tag == "use_decl":
                    continue
                if node.tag == "derive_decl":
                    from derived_codecs import ensure_codec_base_types
                    ensure_codec_base_types(
                        node,
                        self.types,
                        synthesized_headers,
                        self.functions,
                        self.records,
                        self.ctx,
                        timeout_ms=timeout_ms,
                        proof_cache=self.proof_cache if not self.draft else None,
                        draft=self.draft,
                    )
                    pending_derives.append((node, node.value, tuple(c.value for c in node.children)))
                    continue
                if node.tag == "grant":
                    self.ctx.grants.append(GrantRequest(node.value, node.children[0].value if node.children else ""))
                    continue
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
                if node.tag == "adt":
                    before_types = set(self.types)
                    t = register_adt_node(node, self.types, self.ctx, timeout_ms=timeout_ms)
                    for ft_name in sorted(set(self.types) - before_types - {t.name}):
                        if ft_name not in self.records:
                            _record_type(self.types[ft_name], f"type {ft_name} = unset | empty | set(...)", is_shared=True)
                    _record_type(t, spec, is_shared=shared)
                    continue
                if node.tag == "refine":
                    before_types = set(self.types)
                    t = register_refine_node(node, self.types, self.ctx, timeout_ms=timeout_ms)
                    for ft_name in sorted(set(self.types) - before_types - ({t.name} if t else set())):
                        if ft_name not in self.records:
                            _record_type(self.types[ft_name], f"type {ft_name} = unset | empty | set(...)", is_shared=True)
                    if t is not None:
                        _record_type(t, spec, is_shared=shared)
                    continue
                if node.tag == "opaque_type":
                    before_types = set(self.types)
                    t = register_opaque_node(node, self.types, self.ctx, timeout_ms=timeout_ms)
                    for ft_name in sorted(set(self.types) - before_types - {t.name}):
                        if ft_name not in self.records:
                            _record_type(self.types[ft_name], f"type {ft_name} = unset | empty | set(...)", is_shared=True)
                    _record_type(t, spec, is_shared=shared)
                    continue
                if node.tag in {"arena", "buf_decl", "symmap_decl"}:
                    reg_fn = {
                        "arena": register_arena_node,
                        "buf_decl": register_buf_node,
                        "symmap_decl": register_symmap_node,
                    }[node.tag]
                    added_types, added_fns = reg_fn(
                        node, self.types, synthesized_headers, self.functions, self.ctx,
                        timeout_ms=timeout_ms,
                        proof_cache=self.proof_cache if not self.draft else None,
                    )
                    for _, t_dom, t_src in added_types:
                        _record_type(t_dom, t_src, is_shared=True)
                    for fn_name, fn_obj, proof_rep, fn_spec, fn_full in added_fns:
                        pins = {
                            k: self.records[k]["revision"]
                            for ut in {fn_obj.kind, *(tk for _, tk in fn_obj.params)}
                            for part in type_name(ut).split("!")
                            if (k := (element(part) if part.startswith("[") else part).removeprefix("?")) in self.records
                        }
                        synth_pkey = proof_rep.get("proof_key", digest([revision(fn_obj), pins, {}, False]))
                        synth_pstat = proof_rep.get("proof", "checked")
                        clean_rep = {k: v for k, v in proof_rep.items() if k not in {"proof", "proof_key"}}
                        self.records[fn_name] = dict(
                            category="function",
                            review=dict(decision="core"),
                            imports={},
                            types=pins,
                            proof_key=synth_pkey,
                            proof=synth_pstat,
                            revision=digest([revision(fn_obj), pins, {}]),
                            **clean_rep,
                        )
                    continue
                before_types = set(self.types)
                t = typed_domain(node, self.types, ctx=self.ctx)
                for ft_name in sorted(set(self.types) - before_types - {t.name}):
                    if ft_name not in self.records:
                        _record_type(self.types[ft_name], f"type {ft_name} = unset | empty | set(...)", is_shared=True)
                validate_rule(t, self.types)
                Proof(self.types, timeout_ms).check_type(t)
                _record_type(t, spec, is_shared=shared)
            self.ctx.module_name = prev_mod

        if pending_derives:
            from derived_codecs import register_derived_codecs_into_catalogue
            register_derived_codecs_into_catalogue(
                pending_derives,
                self.types,
                synthesized_headers,
                self.functions,
                self.records,
                self.ctx,
                timeout_ms=timeout_ms,
                proof_cache=self.proof_cache if not self.draft else None,
                prove_roundtrips=not self.draft and not self.tier1,
                draft=self.draft,
                tier1=self.tier1,
            )

        headers, bodies = dict(synthesized_headers), {}
        resolved_owners = dict(fn_owners or {})
        if pure:
            connect(self, pure, headers)
        for name, entry_val in sources.items():
            if isinstance(entry_val, tuple) and len(entry_val) == 3 and not isinstance(entry_val, ArraySource):
                spec, source, fn_owner = entry_val
                self.raw[name] = (spec, source)
            else:
                spec, source = entry_val
                fn_owner = resolved_owners.get(name, module_name)
            resolved_owners[name] = fn_owner
            node = function(spec)
            require(node, name not in self.records, f"duplicate entry {name}", "NAME")
            require(node, node.value == name, "name differs from approved declaration", "FIXED")
            before_types = set(self.types)
            headers[name] = Checker(self.types, {}, ctx=self.ctx, caller_module=fn_owner).function(node)
            for ft_name in sorted(set(self.types) - before_types):
                if ft_name not in self.records:
                    _record_type(self.types[ft_name], f"type {ft_name} = unset | empty | set(...)", is_shared=True)
            validate(headers[name], self.types, {}, declaration=True)
            bodies[name] = function(source, body=True)
            require(node, replace(bodies[name], children=bodies[name].children[:-1]) == node,
                    f"{name} changed its approved declaration", "FIXED")

        for lem_node in lemmas_ast:
            register_lemma_node(lem_node, self.types, headers, self.functions, self.ctx, timeout_ms=timeout_ms)

        callee_planes = {
            k: base_catalogue.records[k].get("plane", "host")
            for k in (base_catalogue.functions if base_catalogue is not None else ())
        }
        self._rec_measures = dict(getattr(base_catalogue, "_rec_measures", {})) if base_catalogue is not None else {}
        self._rec_sccs = dict(getattr(base_catalogue, "_rec_sccs", {})) if base_catalogue is not None else {}

        # 1. Typecheck every body against declared headers and extract the module call graph.
        checked_entries = {}
        local_calls = {}
        for name in sorted(sources):
            node = bodies[name]
            review = review_entry(name, decisions.get(name), component=True)
            before_types = set(self.types)
            checker = Checker(self.types, headers, ctx=self.ctx, caller_module=resolved_owners.get(name, module_name))
            array = isinstance(sources[name], ArraySource)
            if array:
                fn, arr_proof = array_leaf(sources[name], headers[name], timeout_ms)
                proof_fn = fn
                proof_calls = set()
            else:
                arr_proof = None
                fn = checker.function(node)
                proof_fn = checker.proof_function
                proof_calls = checker.proof_calls
            for ft_name in sorted(set(self.types) - before_types):
                if ft_name not in self.records:
                    _record_type(self.types[ft_name], f"type {ft_name} = unset | empty | set(...)", is_shared=True)
            require(node, replace(fn, body=None) == headers[name], "contract mismatch", "FIXED")
            if self.tier1 and not array and not fn.atomic and not fn.tier1:
                headers[name] = replace(headers[name], tier1=True)
                fn = replace(fn, tier1=True)
                proof_fn = replace(proof_fn, tier1=True)
            checked_entries[name] = (node, review, checker, array, fn, arr_proof, proof_fn, proof_calls)
            local_calls[name] = sorted(c for c in checker.calls if c in sources)

        # 2. Tarjan SCC decomposition in bottom-up topological order (callees before callers).
        sccs = _call_components(local_calls)

        # 3. Verify and register each SCC.
        for scc_names in sccs:
            scc_set = frozenset(scc_names)
            is_rec = len(scc_names) > 1 or (scc_names[0] in checked_entries[scc_names[0]][2].calls)
            if is_rec:
                for name in scc_names:
                    node, _, checker, array, fn, _, proof_fn, proof_calls = checked_entries[name]
                    require(node, not array, "the array proof profile does not support recursion", "UNSUPPORTED")
                    require(node, not fn.atomic, "an @atomic transaction entry point cannot be recursive", "ATOMIC")
            scc_bundle_digest = (
                digest({m: revision(checked_entries[m][4]) for m in scc_names}) if is_rec else ""
            )

            # Infer plane and validate One Core representation for all members of the SCC first.
            scc_planes = {}
            for name in scc_names:
                node, _, checker, _, fn, _, proof_fn, proof_calls = checked_entries[name]
                plane_info = infer_function_plane(
                    node,
                    types=self.types,
                    callee_planes=callee_planes,
                    recursive_fns=set(scc_set) if is_rec else None,
                    enforce_annotations=True,
                )
                scc_planes[name] = plane_info
                callee_planes[name] = plane_info["effective_plane"]
                for root in (*fn.pre, *fn.post, fn.body):
                    for expr in walk(root):
                        if (expr.op in {"var", "let", "mut", "ok", "when_ok", "when_some", "all", "any", "gen", "sum"}
                                and expr.value in checker.calls):
                            raise Diagnostic("NAME", expr.at, f"binding shadows imported {expr.value}")
                if checker.calls.intersection({*dict(fn.params), fn.result, *fn.sizes}):
                    raise Diagnostic("NAME", node.at, "import shadows a parameter or result")
                validate(fn, self.types, {k: headers[k] for k in checker.calls})
                if proof_fn is not fn:
                    all_h = {**headers, **self.ctx.lemmas}
                    validate(proof_fn, self.types, {k: all_h[k] for k in proof_calls})

            # Resolve recursion measures & tail-recursion profile for recursive SCCs.
            scc_fn_map = {m: checked_entries[m][4] for m in scc_names}
            scc_measures = {}
            tail_only = False
            if is_rec:
                if len(scc_names) > 1:
                    for m in scc_names:
                        m_fn = scc_fn_map[m]
                        if m_fn.measure is None:
                            raise Diagnostic(
                                "E-REC-MEASURE",
                                m_fn.at,
                                f"mutually recursive function {m} requires an explicit 'measure <expr>' clause",
                            )
                        scc_measures[m] = m_fn.measure
                else:
                    only_name = scc_names[0]
                    only_fn = scc_fn_map[only_name]
                    tail_only = is_self_tail_recursive(only_fn, scc_size=1)
                    if only_fn.measure is not None:
                        scc_measures[only_name] = only_fn.measure

            # Verify each function in the SCC.
            scc_proofs = {}
            scc_unproved = {}
            scc_reused = {}
            scc_keys = {}
            scc_links = {}
            scc_pins = {}

            for name in scc_names:
                node, review, checker, array, fn, arr_proof, proof_fn, proof_calls = checked_entries[name]
                anns = {p.tag for p in node.children if p.tag in {"notrap", "guaranteed"}}
                infallible_sig = "!" not in fn.kind and fn.kind not in self.ctx.payload_outcomes and not fn.atomic
                require_stack_bound = (not self.draft) and (
                    "notrap" in anns or "guaranteed" in anns or infallible_sig
                )
                links = {
                    k: (scc_bundle_digest if (is_rec and k in scc_set) else self.records[k]["revision"])
                    for k in sorted(checker.calls)
                }
                uses = {fn.kind, *(k for _, k in fn.params)}
                for root in (*fn.pre, *fn.post, fn.body):
                    uses.update(e.kind for e in walk(root))
                pins = {k: self.records[k]["revision"] for t in uses for part in type_name(t).split("!")
                        if (k := (element(part) if part.startswith("[") else part).removeprefix("?")) in self.types
                        and k in self.records}
                key = digest([revision(fn), pins, links, array])
                scc_keys[name] = key
                scc_links[name] = links
                scc_pins[name] = pins
                reused = False
                unproved_reason = None
                proof = arr_proof
                try:
                    if not array and not is_rec and previous and key in previous._evidence and proof_fn is fn and not self.draft:
                        proof = json.loads(previous._evidence[key])
                        Machine(self.types, self.functions).run(fn, proof["sample"])
                        reused = True
                    elif not array:
                        all_h = {**headers, **self.ctx.lemmas}
                        all_impls = {**self.functions, **self.ctx.lemma_impls, **scc_fn_map}
                        if is_rec:
                            cands = (
                                [scc_measures[name]]
                                if name in scc_measures
                                else infer_simple_recursion_measures(fn, self.types)
                            )
                            if not cands:
                                raise Diagnostic(
                                    "E-REC-MEASURE",
                                    fn.at,
                                    f"recursive function {fn.name} requires an explicit 'measure <expr>' clause",
                                )
                            last_rec_err = None
                            proof = None
                            chosen_m = None
                            for m_cand in cands:
                                trial_measures = {**scc_measures, name: m_cand}
                                rec_info = {
                                    "scc": scc_set,
                                    "measures": trial_measures,
                                    "tail_only": tail_only,
                                    "max_stack_depth": MAX_SAFE_STACK_DEPTH,
                                    "require_stack_bound": require_stack_bound,
                                }
                                try:
                                    if self.proof_cache is not None and not self.draft:
                                        proof = self.proof_cache.verify(
                                            proof_fn,
                                            self.types,
                                            {k: all_h[k] for k in proof_calls},
                                            all_impls,
                                            timeout_ms=timeout_ms,
                                            recursion_info=rec_info,
                                            tier1=fn.tier1,
                                        )
                                    else:
                                        proof = verify(
                                            proof_fn,
                                            self.types,
                                            {k: all_h[k] for k in proof_calls},
                                            timeout_ms,
                                            implementations=all_impls,
                                            recursion_info=rec_info,
                                            tier1=fn.tier1,
                                        )
                                    chosen_m = m_cand
                                    break
                                except Diagnostic as exc_cand:
                                    last_rec_err = exc_cand
                                    if name in scc_measures or exc_cand.code not in {"MEASURE", "DESCENT", "UNKNOWN", "E-STACK-BOUND"}:
                                        raise
                            if proof is None:
                                assert last_rec_err is not None
                                raise last_rec_err
                            scc_measures[name] = chosen_m
                            self._rec_measures[name] = chosen_m
                            self._rec_sccs[name] = scc_set
                        else:
                            if self.proof_cache is not None and not self.draft:
                                proof = self.proof_cache.verify(
                                    proof_fn,
                                    self.types,
                                    {k: all_h[k] for k in proof_calls},
                                    all_impls,
                                    timeout_ms=timeout_ms,
                                    tier1=fn.tier1,
                                )
                            else:
                                proof = verify(
                                    proof_fn,
                                    self.types,
                                    {k: all_h[k] for k in proof_calls},
                                    timeout_ms,
                                    implementations=all_impls,
                                    tier1=fn.tier1,
                                )
                        if proof_fn is not fn:
                            Machine(
                                self.types,
                                {**self.functions, **scc_fn_map},
                                rec_measures=self._rec_measures,
                                rec_sccs=self._rec_sccs,
                            ).run(fn, proof["sample"])
                except Diagnostic as exc:
                    if self.draft and not array:
                        unproved_reason = f"{exc.code}: {exc.message}"
                        proof = dict(status="draft", guaranteed=False, checks=0)
                    else:
                        if not exc.message.startswith(f"{name}:"):
                            exc.message = f"{name}: {exc.message}"
                        raise

                scc_proofs[name] = proof
                scc_unproved[name] = unproved_reason
                scc_reused[name] = reused

            # Compute transitive @notrap / stack-trap profiles across the SCC (fixed point for mutual calls).
            local_may_trap = {}
            for name in scc_names:
                _, _, checker, _, fn, _, _, _ = checked_entries[name]
                proof = scc_proofs[name]
                unproved_reason = scc_unproved[name]
                ext_trapping = [
                    c for c in sorted(checker.calls - scc_set)
                    if self.ctx.trap_profiles.get(c, {}).get("may_trap", False)
                ]
                unbounded_rec_stack = is_rec and not tail_only and not proof.get("stack_bounded", True)
                local_may_trap[name] = (
                    bool(ext_trapping)
                    or unbounded_rec_stack
                    or (self.draft and (checker.explicit_checks > 0 or unproved_reason is not None))
                )
            scc_any_trap = any(local_may_trap.values()) if len(scc_names) > 1 else False

            for name in scc_names:
                node, review, checker, array, fn, _, _, _ = checked_entries[name]
                proof = scc_proofs[name]
                unproved_reason = scc_unproved[name]
                reused = scc_reused[name]
                plane_info = scc_planes[name]
                anns = {p.tag for p in node.children if p.tag in {"notrap", "guaranteed"}}
                infallible_sig = "!" not in fn.kind and fn.kind not in self.ctx.payload_outcomes and not fn.atomic
                trapping_callees = [
                    c for c in sorted(checker.calls)
                    if (local_may_trap[c] if c in scc_set else self.ctx.trap_profiles.get(c, {}).get("may_trap", False))
                ]
                if not self.draft and ("notrap" in anns or "guaranteed" in anns or infallible_sig) and trapping_callees:
                    raise Diagnostic(
                        "E-TRAP-RISK",
                        fn.at,
                        f"release build of {fn.name} cannot guarantee @notrap: calls potentially trapping helper(s) {trapping_callees}",
                    )
                may_trap = local_may_trap[name] or scc_any_trap or bool(trapping_callees)
                notrap_proved = (not may_trap) and (unproved_reason is None)
                if not self.draft and "notrap" in anns and not notrap_proved:
                    raise Diagnostic("E-NOTRAP", fn.at, f"could not prove @notrap for {fn.name}")

                self.ctx.trap_profiles[name] = {
                    "name": name,
                    "mode": "draft" if self.draft else "release",
                    "explicit_checks": checker.explicit_checks,
                    "proved_checks_elided": checker.explicit_checks if (not self.draft and checker.explicit_checks > 0) else 0,
                    "may_trap": may_trap,
                    "notrap_proved": notrap_proved,
                    "guaranteed": notrap_proved and infallible_sig,
                    "trapping_callees": trapping_callees,
                    "draft_unproved_obligation": unproved_reason,
                }
                if may_trap:
                    proof = {**proof, "guaranteed": False}

                key = proof.get("proof_key", scc_keys[name]) if isinstance(proof, dict) else scc_keys[name]
                proof_status = (
                    "reused"
                    if reused
                    else ("draft" if unproved_reason else (proof.get("proof", "checked") if isinstance(proof, dict) else "checked"))
                )
                clean_proof = {k: v for k, v in proof.items() if k not in {"proof", "proof_key"}}
                links = scc_links[name]
                pins = scc_pins[name]
                evidence[key] = json.dumps(clean_proof)
                self.records[name] = dict(category="function", review=review, imports=links, types=pins,
                                          proof_key=key, proof=proof_status,
                                          revision=digest([revision(fn), pins, links]),
                                          plane=plane_info["effective_plane"],
                                          may_trap=may_trap,
                                          **clean_proof)
                self.functions[name] = fn
        base_keys = set(base_catalogue.records) if base_catalogue is not None else set()
        extra = set(decisions) - {k for k, v in self.records.items()
                                  if k not in base_keys and v["review"]["decision"] != "core" and v.get("profile") != "pure"}
        if extra:
            raise Diagnostic("REVIEW", At(1, 1), f"stale review entries {sorted(extra)}")
        # Surface the entire private dependency chain (including across recursive SCCs).
        for rec_name, record in self.records.items():
            private = set()
            seen_deps = {rec_name}
            work = list((*record["imports"], *record.get("types", {})))
            while work:
                dep = work.pop()
                if dep in seen_deps or dep not in self.records:
                    continue
                seen_deps.add(dep)
                parent = self.records[dep]
                if parent["review"]["decision"] == "private":
                    private.add(dep)
                if "private_dependencies" in parent:
                    private.update(parent["private_dependencies"])
                else:
                    work.extend((*parent["imports"], *parent.get("types", {})))
            record["private_dependencies"] = sorted(private)
            if private and record["review"]["decision"] == "candidate":
                record["review_warning"] = "Keep this local. Review the private dependencies before proposing reuse."
        admit(self, previous)
        self._evidence = MappingProxyType(evidence)
        self.code_snapshot = digest({k: r["revision"] for k, r in self.records.items()})
        # Retain the v1 store identity when there are no retired names.
        self.snapshot = digest({k: [r["revision"], r["review"]] + ([r["replacement"]] if r.get("replacement") else [])
                                for k, r in self.records.items()})
        self.grants = tuple(self.ctx.grants)
        self.storage_plans = dict(getattr(base_catalogue, "storage_plans", {})) if base_catalogue is not None else {}
        self.storage_sources = dict(getattr(base_catalogue, "storage_sources", {})) if base_catalogue is not None else {}
        self.migration_plans = list(getattr(base_catalogue, "migration_plans", ())) if base_catalogue is not None else []
        self.scope_plans = dict(getattr(base_catalogue, "scope_plans", {})) if base_catalogue is not None else {}
        self.pipeline_plans = dict(getattr(base_catalogue, "pipeline_plans", {})) if base_catalogue is not None else {}
        self.device_plans = dict(getattr(base_catalogue, "device_plans", {})) if base_catalogue is not None else {}

    @staticmethod
    def _sources_detailed(path, *, ancestors=()):
        seen = set(ancestors)
        chain = []
        while True:
            path = path.resolve()
            if path in seen:
                raise Diagnostic("CYCLE", At(1, 1), f"repeated catalogue base {path.name}")
            seen.add(path)
            data = tomllib.loads(read(path))
            parent = data.pop("base", None)
            if (set(data) != {"types", "review", "component"} or not isinstance(data["review"], dict)
                    or not isinstance(data["component"], list)):
                raise ValueError("expected types, review and component entries")
            chain.append((path, data))
            if not parent:
                break
            path = path.parent / parent

        types_batches, sources, reviews, owners = [], {}, {}, {}
        for path, data in reversed(chain):
            mod_owner = path.stem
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
                owners[node.value] = mod_owner
            types_batches.append((mod_owner, read(path.parent / data["types"]) + "\n"))
        return types_batches, sources, reviews, owners

    @staticmethod
    def sources(path, *, ancestors=()):
        types_batches, sources, reviews, _ = Catalogue._sources_detailed(path, ancestors=ancestors)
        return "".join(chunk for _, chunk in types_batches), sources, reviews

    @staticmethod
    def _find_use_module_path(mod_spec: str, search_paths: tuple[Path, ...], *, at: At) -> Path:
        segs = mod_spec.split("::")
        core_root = Path(__file__).resolve().parent
        roots: list[Path] = []
        for sp in (*search_paths, core_root, core_root / "layer0"):
            rp = Path(sp).resolve()
            if rp not in roots:
                roots.append(rp)
        rel = Path(*segs)
        rel_sub = Path(*segs[1:]) if (len(segs) > 1 and segs[0] == "layer0") else None
        for root in roots:
            cands = [root / f"{rel}.daj", root / f"{rel}.spec.daj"]
            if rel_sub is not None and root.name == "layer0":
                cands.extend([root / f"{rel_sub}.daj", root / f"{rel_sub}.spec.daj"])
            for cand in cands:
                if cand.is_file():
                    return cand.resolve()
        raise Diagnostic("E-IMPORT-NOT-FOUND", at, f"cannot locate imported DAJ module '{mod_spec}'")

    @classmethod
    def _resolve_use_imports(
        cls,
        use_nodes,
        *,
        base_catalogue: "Catalogue | None",
        search_paths: tuple[Path, ...],
        import_stack: tuple[Path, ...],
        loaded_paths: list[Path],
        timeout_ms: int,
        pure=None,
        draft: bool = False,
        proof_cache=None,
        tier1: bool = False,
    ) -> "Catalogue | None":
        # Walk imports in source order and compile on the way back out.
        # A long dependency chain shouldn't consume the Python call stack.
        acc = base_catalogue
        loaded = set(loaded_paths)
        active = dict.fromkeys(import_stack)
        pending = [(iter(use_nodes), search_paths, None)]
        while pending:
            edges, roots, current = pending[-1]
            u_node = next(edges, None)
            if u_node is not None:
                target = cls._find_use_module_path(u_node.value, roots, at=u_node.at)
                if target in active:
                    chain = " -> ".join(p.name.removesuffix(".daj").removesuffix(".spec")
                                        for p in (*active, target))
                    raise Diagnostic("E-IMPORT-CYCLE", u_node.at, f"cyclic module import: {chain}")
                if target not in loaded:
                    active[target] = None
                    src = read(target)
                    ast = parse(src, domain=True)
                    uses = tuple(c for c in ast.children if c.tag == "use_decl")
                    paths = tuple(dict.fromkeys((target.parent, *roots)))
                    pending.append((iter(uses), paths, (target, src, ast, uses)))
                continue

            pending.pop()
            if current is None:
                continue
            path, src, ast, uses = current
            acc = cls._from_linked_module(
                src, ast, uses, module_name=path.name.removesuffix(".daj").removesuffix(".spec"),
                timeout_ms=timeout_ms, pure=pure if acc is None else None,
                base_catalogue=acc, previous=None, draft=draft, proof_cache=proof_cache, tier1=tier1,
            )
            del active[path]
            loaded.add(path)
            loaded_paths.append(path)
        return acc

    @classmethod
    def from_module(cls, source: str, *, module_name: str = "main", timeout_ms: int = 5000,
                    pure=None, previous=None, base_catalogue: "Catalogue | None" = None,
                    draft: bool = False, search_paths=(), cache_dir=None, proof_cache=None,
                    tier1: bool = False, _import_stack=(), _loaded_paths=None) -> "Catalogue":
        """Compile and verify a unified multi-item `.daj` module (resolving any `use` imports) into a `Catalogue`."""
        if proof_cache is None and cache_dir is not None:
            from proof_cache import ProofCache
            proof_cache = ProofCache(Path(cache_dir))

        raw_ast = parse(source, "rust", fragment="module", domain=True)
        use_nodes = tuple(c for c in raw_ast.children if c.tag == "use_decl")
        if use_nodes:
            loaded_list = _loaded_paths if _loaded_paths is not None else []
            norm_search = tuple(Path(p) for p in search_paths)
            base_catalogue = cls._resolve_use_imports(
                use_nodes,
                base_catalogue=base_catalogue,
                search_paths=norm_search,
                import_stack=tuple(_import_stack),
                loaded_paths=loaded_list,
                timeout_ms=timeout_ms,
                pure=pure,
                draft=draft,
                proof_cache=proof_cache,
                tier1=tier1,
            )
            if base_catalogue is not None:
                pure = None
        return cls._from_linked_module(
            source, raw_ast, use_nodes, module_name=module_name, timeout_ms=timeout_ms, pure=pure,
            previous=previous, base_catalogue=base_catalogue, draft=draft, proof_cache=proof_cache, tier1=tier1,
        )

    @classmethod
    def _from_linked_module(cls, source, raw_ast, use_nodes, *, module_name, timeout_ms, pure,
                            previous, base_catalogue, draft, proof_cache, tier1):
        from fmt import _Emitter, _brace_map
        from parser import lex as _lex
        from unified_device import compile_module_device
        from unified_platform import ast_uses_guarded, compile_module_platform, preprocess_guarded_ast

        from cap_bundles import ast_uses_bundles_or_multicap, preprocess_bundle_ast

        bundle_specs = {}
        bundle_synth: set[str] = set()
        base_bundles = base_catalogue.ctx.bundles if base_catalogue is not None else None
        if ast_uses_bundles_or_multicap(raw_ast, base_bundles):
            base_types = base_catalogue.types if base_catalogue is not None else None
            raw_ast, bundle_specs, bundle_synth = preprocess_bundle_ast(
                raw_ast, base_types=base_types, base_bundles=base_bundles
            )
        guarded_policies = {}
        guarded_synth: set[str] = set(bundle_synth)
        if ast_uses_guarded(raw_ast):
            base_types = base_catalogue.types if base_catalogue is not None else None
            ast, guarded_policies, g_synth = preprocess_guarded_ast(raw_ast, base_types=base_types)
            guarded_synth.update(g_synth)
        else:
            ast = raw_ast

        type_tags = {"grant", "derive_decl", "type", "adt", "refine", "opaque_type", "cap", "provider", "arena", "buf_decl", "symmap_decl"}
        type_nodes = tuple(c for c in ast.children if c.tag in type_tags)
        lemma_nodes = tuple(c for c in ast.children if c.tag == "lemma")
        fn_nodes = [c for c in ast.children if c.tag == "fn"]

        closing = _brace_map(_lex(source, domain=True))
        types_src = ""
        if type_nodes:
            em = _Emitter(closing)
            for tn in type_nodes:
                em.emit_type_decl(tn)
            types_src = "\n".join("  " * ln.indent + ln.text for ln in em.lines) + "\n"

        sources_map = {}
        decisions = {}
        for t_node in type_nodes:
            if t_node.value in guarded_synth:
                continue
            if t_node.tag in {"type", "adt", "opaque_type", "cap"} or (
                t_node.tag == "refine" and t_node.children[0].tag != "size"
            ):
                decisions[t_node.value] = dict(decision="private", reason="local unified module type")

        for fn_n in fn_nodes:
            require(fn_n, fn_n.children and fn_n.children[-1].tag == "block",
                    f"function {fn_n.value} in unified module requires an implementation body", "FIXED")
            header_n = replace(fn_n, children=fn_n.children[:-1])
            em_spec = _Emitter(closing)
            em_spec.emit_function(header_n)
            spec_s = "\n".join("  " * ln.indent + ln.text for ln in em_spec.lines) + "\n"
            em_body = _Emitter(closing)
            em_body.emit_function(fn_n)
            body_s = "\n".join("  " * ln.indent + ln.text for ln in em_body.lines) + "\n"
            sources_map[fn_n.value] = (spec_s, body_s, module_name)
            decisions[fn_n.value] = dict(decision="private", reason="local unified module function", parts="none")

        cat = cls(
            [(module_name, types_src)],
            sources_map,
            decisions,
            timeout_ms=timeout_ms,
            pure=pure,
            previous=previous,
            module_name=module_name,
            base_catalogue=base_catalogue,
            draft=draft,
            lemmas_ast=lemma_nodes,
            extra_synthesized=guarded_synth,
            proof_cache=proof_cache,
            tier1=tier1,
            imports_used=tuple(u.value for u in use_nodes),
        )
        if bundle_specs:
            cat.ctx.bundles.update(bundle_specs)
        if guarded_policies:
            cat.ctx.platform_policies.update(guarded_policies)
            cat.ctx.synthesized_entries.update(guarded_synth)
        raw_fn_map = {c.value: c for c in raw_ast.children if c.tag == "fn"}
        compile_module_platform(
            cat,
            ast,
            closing,
            raw_fn_nodes=raw_fn_map,
            previous=previous,
            base_catalogue=base_catalogue,
        )
        compile_module_device(cat, ast, closing)
        return cat

    @staticmethod
    def _replace_fn_in_module_source(src: str, fn_name: str, new_fn_src: str) -> tuple[str, bool]:
        from ast_edit import _rebuild_source_from_ast
        ast = parse(src, "rust", fragment="module", domain=True)
        rep_node = function(new_fn_src, body=True)
        require(rep_node, rep_node.value == fn_name,
                f"replacement function {rep_node.value} does not match {fn_name}", "NAME")
        found = False
        new_children = []
        for ch in ast.children:
            if ch.tag == "fn" and ch.value == fn_name:
                new_children.append(rep_node)
                found = True
            else:
                new_children.append(ch)
        if not found:
            return src, False
        return _rebuild_source_from_ast(replace(ast, children=tuple(new_children))), True

    @classmethod
    def load(cls, path, *, override=None, timeout_ms=5000, pure=None, previous=None, draft=False,
             search_paths=(), cache_dir=None, proof_cache=None, tier1=False):
        path = Path(path).resolve()
        if proof_cache is None and cache_dir is not None:
            from proof_cache import ProofCache
            proof_cache = ProofCache(Path(cache_dir))
        if path.suffix == ".daj":
            src = read(path)
            if override:
                src, ok = cls._replace_fn_in_module_source(src, override[0], override[1])
                if not ok:
                    raise KeyError(override[0])
            mod_stem = path.name[:-9] if path.name.endswith(".spec.daj") else path.stem
            return cls.from_module(
                src,
                module_name=mod_stem,
                timeout_ms=timeout_ms,
                pure=pure,
                previous=previous,
                draft=draft,
                search_paths=(path.parent, *(Path(p) for p in search_paths)),
                proof_cache=proof_cache,
                tier1=tier1,
                _import_stack=(path,),
                _loaded_paths=[path],
            )
        raw_toml = tomllib.loads(read(path))
        if "modules" in raw_toml:
            allowed_keys = {"modules", "base"}
            if not set(raw_toml).issubset(allowed_keys) or not isinstance(raw_toml["modules"], list) or not raw_toml["modules"]:
                raise ValueError("unified module manifest expects modules = [...] and optional base")
            acc = (
                cls.load(path.parent / raw_toml["base"], timeout_ms=timeout_ms, pure=pure, draft=draft,
                         search_paths=search_paths, proof_cache=proof_cache, tier1=tier1)
                if "base" in raw_toml else None
            )
            mod_list = raw_toml["modules"]
            replaced_any = False
            loaded_list = []
            for idx, mod_rel in enumerate(mod_list):
                mod_path = (path.parent / mod_rel).resolve()
                mod_src = read(mod_path)
                if override:
                    mod_src, hit = cls._replace_fn_in_module_source(mod_src, override[0], override[1])
                    replaced_any = replaced_any or hit
                is_last = idx == len(mod_list) - 1
                mod_stem = mod_path.name[:-9] if mod_path.name.endswith(".spec.daj") else mod_path.stem
                acc = cls.from_module(
                    mod_src,
                    module_name=mod_stem,
                    timeout_ms=timeout_ms,
                    pure=pure if acc is None else None,
                    previous=previous if is_last else None,
                    base_catalogue=acc,
                    draft=draft,
                    search_paths=(mod_path.parent, *(Path(p) for p in search_paths)),
                    proof_cache=proof_cache,
                    tier1=tier1,
                    _import_stack=(mod_path,),
                    _loaded_paths=loaded_list,
                )
                if mod_path not in loaded_list:
                    loaded_list.append(mod_path)
            if override and not replaced_any:
                raise KeyError(override[0])
            return acc
        declarations, sources, reviews, owners = cls._sources_detailed(path)
        if override:
            name, body = override
            prior = sources[name]
            sources[name] = ArraySource(prior.spec, body) if isinstance(prior, ArraySource) else (prior[0], body)
        return cls(declarations, sources, reviews, timeout_ms=timeout_ms, pure=pure, previous=previous,
                   module_name=path.stem, draft=draft, fn_owners=owners, proof_cache=proof_cache, tier1=tier1)

    def run(self, name, inputs, *, fuel=100000):
        machine = Machine(
            self.types,
            self.functions,
            fuel=fuel,
            rec_measures=getattr(self, "_rec_measures", None),
            rec_sccs=getattr(self, "_rec_sccs", None),
        )
        fn = self.functions[name]
        if target := self.records[name]["replacement"]:
            raise Diagnostic("DEPRECATED", fn.at, f"{name} is deprecated. Use {target}.")
        require(fn, not fn.atomic, "invoke a transaction through the store protocol", "ATOMIC")
        result = machine.run(fn, inputs)
        if fn.loan:
            return dict(result=result, state={fn.loan[0]: machine.state})
        return result

    def decode(self, name_or_kind: str, raw: object) -> object:
        """Decode an ADT or payload `T ! E` outcome returned by Core (`cat.run`) or Wasm (`Image.run`)."""
        from unified_frontend import decode_adt_value
        kind = self.functions[name_or_kind].kind if name_or_kind in self.functions else name_or_kind
        return decode_adt_value(self.ctx, kind, raw)

    def render_template(self, name: str, inputs: dict, *, wasm: bool = False):
        """Execute a verified `.daj` template-building function and materialize its `SqlQuery`/`HtmlFragment`/`SafeUrl`/`RelPath`."""
        from unified_frontend import render_template_value
        if wasm:
            from one_wasm import Image
            raw = Image(self, name).run(inputs)
        else:
            raw = self.run(name, inputs)
        return render_template_value(self.ctx, raw, inputs)

    def start_scope(self, name: str, inputs: dict, *, wasm: bool = False, **options):
        """Start a verified `scope` declared in this unified `.daj` module."""
        if wasm:
            from task_scope import compile_scope
            from fmt import _Emitter, _brace_map
            from parser import lex as _lex
            for src_key in self.scope_plans:
                if src_key == name:
                    break
            else:
                raise KeyError(name)
            # Recompile plan with Wasm images bound for worker pools
            plan = self.scope_plans[name]
            from dataclasses import replace as _replace
            from one_wasm import Image
            wasm_tasks = tuple(
                _replace(t, handler=_replace(t.handler, image=Image(self, t.handler.name)))
                for t in plan.tasks
            )
            return _replace(plan, tasks=wasm_tasks).start(inputs, **options)
        return self.scope_plans[name].start(inputs, **options)

    def find(self, spec):
        if self.pure or any(row.get("replacement") for row in self.records.values()):
            from unified import discover
            return discover(self, spec)
        wanted = Checker(self.types, {}, ctx=self.ctx).function(function(spec))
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
        draft = getattr(args, "draft", False)
        tier1 = getattr(args, "tier1", False)
        cache_dir = getattr(args, "cache_dir", None)
        prior = None
        for path in args.previous:
            prior = Catalogue.load(path, pure=pure, previous=prior, draft=draft, cache_dir=cache_dir, tier1=tier1)
        library = Catalogue.load(args.path, override=override, pure=pure, previous=prior,
                                 draft=draft, cache_dir=cache_dir, tier1=tier1)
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

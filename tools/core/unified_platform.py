"""Unified @host platform declarations inside `.daj` modules (Milestone 58 / 2b).

Consolidates standalone sidecar manifests into one unified `.daj` module pipeline:
  - `policy Name on GateCap ! ErrType { ... }` + `Guarded[T, P]`, `Secret[T]`, `Decision[P]` (`once`), `DurableDecision[P]`
  - `persist Cap.rows via fn(creating, expected) { ... }` (declarative SQLite persistence + authorizer + pin)
  - `migrate OldCap.rows -> NewCap.rows via fn;` (Z3-verified atomic SQLite schema migrations)
  - `scope owner(sched: Sched) drain_ms N { ... }` (work-bounded structured worker scopes)
  - `pipeline name drain_ms N { stage ...; }` (multi-stage bounded channels, wait-graph acyclicity prover & ordered collector)
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from threading import Thread
import time

from core_ir import type_name
from domain_core import require
from domain_run import Machine
from fmt import _Emitter
from guarded import (
    PolicySpec,
    _GuardAnalyzer,
    _decision_record_name,
    _lower_type_name,
)
from migration import compile_migration
from one_wasm import Image
from parser import parse
from persistence import compile_storage
from pipeline_scope import BoundedChannel, SequenceOrderedCollector, WaitEdge, prove_wait_graph_acyclic
from task_scope import compile_scope, work_bound
from tree import At, Diagnostic, Node, walk as walk_ast


def ast_uses_guarded(ast: Node) -> bool:
    """Return True iff `ast` declares a `policy` or uses `Secret[...]`, `Guarded[...]`, or `*Decision[...]`."""
    for sub in walk_ast(ast):
        if sub.tag in {"policy_decl", "policy_call"}:
            return True
        if sub.tag == "base" and any(
            tok in sub.value for tok in ("Secret[", "Guarded[", "Decision[", "DurableDecision[")
        ):
            return True
    return False


def _policy_spec_from_node(node: Node) -> PolicySpec:
    pol_name = node.value
    cap_node, err_node, *opts = node.children
    cfg = {
        "denied": "denied",
        "revoked": "revoked",
        "mismatch": "mismatch",
        "durable": "false",
        "aggregate": "false",
    }
    for opt in opts:
        cfg[opt.value] = opt.children[0].value
    return PolicySpec(
        name=pol_name,
        capability=cap_node.value,
        error_type=err_node.value,
        denied_variant=cfg["denied"],
        revoked_variant=cfg["revoked"],
        mismatch_variant=cfg["mismatch"],
        finish_after_revocation=(cfg["durable"] == "true"),
        allow_aggregate=(cfg["aggregate"] == "true"),
    )


def _synthesize_policy_fn_sources(pol: str, pspec: PolicySpec, cap_info: dict) -> list[str]:
    low = pol.lower()
    cap = pspec.capability
    table = cap_info["table"]
    limit = cap_info["size"]
    err = pspec.error_type
    denied = pspec.denied_variant
    revoked = pspec.revoked_variant
    mismatch = pspec.mismatch_variant
    dec_t = _decision_record_name(pol, False)

    sources = [
        f"""fn decide_{low}(gate: &read {cap}, viewer: u32, doc_id: u32) -> r: {dec_t} ! {err}
  pre doc_id < {limit}
  post r is err({denied}) == (not gate.{table}[doc_id].active or (gate.{table}[doc_id].owner != viewer and gate.{table}[doc_id].grantee != viewer))
  post not (r is err({revoked})) and not (r is err({mismatch}))
  post r is ok(d) => d.viewer == viewer and d.doc_id == doc_id
{{
  if gate.{table}[doc_id].active and (gate.{table}[doc_id].owner == viewer or gate.{table}[doc_id].grantee == viewer) {{
    ok({{viewer: viewer, doc_id: doc_id}})
  }} else {{
    err({denied})
  }}
}}
""",
        f"""fn release_{low}(gate: &read {cap}, viewer: u32, doc_id: u32, payload: u32, dec: {dec_t}) -> r: u32 ! {err}
  pre doc_id < {limit}
  post r is err({mismatch}) == (dec.viewer != viewer or dec.doc_id != doc_id)
  post not (r is err({mismatch})) => (r is err({revoked}) == (not gate.{table}[doc_id].active or (gate.{table}[doc_id].owner != viewer and gate.{table}[doc_id].grantee != viewer)))
  post not (r is err({denied}))
  post r is ok(v) => v == payload
{{
  if dec.viewer != viewer or dec.doc_id != doc_id {{
    err({mismatch})
  }} else {{
    if not gate.{table}[doc_id].active or (gate.{table}[doc_id].owner != viewer and gate.{table}[doc_id].grantee != viewer) {{
      err({revoked})
    }} else {{
      ok(payload)
    }}
  }}
}}
""",
    ]

    if pspec.finish_after_revocation:
        ddec_t = _decision_record_name(pol, True)
        sources.append(f"""fn decide_durable_{low}(gate: &read {cap}, viewer: u32, doc_id: u32) -> r: {ddec_t} ! {err}
  pre doc_id < {limit}
  post r is err({denied}) == (not gate.{table}[doc_id].active or (gate.{table}[doc_id].owner != viewer and gate.{table}[doc_id].grantee != viewer))
  post not (r is err({revoked})) and not (r is err({mismatch}))
  post r is ok(d) => d.viewer == viewer and d.doc_id == doc_id and d.version == gate.{table}[doc_id].version
{{
  if gate.{table}[doc_id].active and (gate.{table}[doc_id].owner == viewer or gate.{table}[doc_id].grantee == viewer) {{
    ok({{viewer: viewer, doc_id: doc_id, version: gate.{table}[doc_id].version}})
  }} else {{
    err({denied})
  }}
}}
""")
        sources.append(f"""fn release_durable_{low}(viewer: u32, doc_id: u32, doc_version: u32, payload: u32, dec: {ddec_t}) -> r: u32 ! {err}
  post r is err({mismatch}) == (dec.viewer != viewer or dec.doc_id != doc_id or dec.version != doc_version)
  post not (r is err({denied})) and not (r is err({revoked}))
  post r is ok(v) => v == payload
{{
  if dec.viewer != viewer or dec.doc_id != doc_id or dec.version != doc_version {{
    err({mismatch})
  }} else {{
    ok(payload)
  }}
}}
""")

    if pspec.allow_aggregate:
        sources.append(f"""fn release_aggregate_{low}(gate: &read {cap}, viewer: u32, total: u32) -> r: u32 ! {err}
  post r is err({denied}) == (not gate.{table}[0].auditor_enabled or gate.{table}[0].auditor != viewer)
  post not (r is err({revoked})) and not (r is err({mismatch}))
  post r is ok(v) => v == total
{{
  if gate.{table}[0].auditor_enabled and gate.{table}[0].auditor == viewer {{
    ok(total)
  }} else {{
    err({denied})
  }}
}}
""")

    return sources


def preprocess_guarded_ast(ast: Node, *, base_types: dict | None = None) -> tuple[Node, dict[str, PolicySpec], set[str]]:
    """Enforce information-flow taint, Secret opacity, and `once` linearity on a unified `.daj` AST and lower to One Core AST."""
    policies: dict[str, PolicySpec] = {}
    raw_types: dict[str, dict] = {}
    synthesized_names: set[str] = set()

    if base_types:
        for t_name, dom in base_types.items():
            if dom.size:
                raw_types[t_name] = {"size": dom.size, "table": dom.fields[0][0], "row_type": dom.fields[0][1]}
            elif dom.fields:
                raw_types[t_name] = {"fields": list(dom.fields)}
            else:
                raw_types[t_name] = {}

    type_and_other_items: list[Node] = []
    user_fn_nodes: list[Node] = []

    for child in ast.children:
        if child.tag == "policy_decl":
            require(child, child.value not in policies, f"duplicate policy {child.value}", "NAME")
            policies[child.value] = _policy_spec_from_node(child)
        elif child.tag == "cap":
            model_node = child.children[0]
            m_val = model_node.children[0].value
            sz = int(m_val[1:m_val.index("]")])
            r_type = m_val.split("]", 1)[1]
            raw_types[child.value] = {"size": sz, "table": model_node.value, "row_type": r_type}
            type_and_other_items.append(child)
        elif child.tag in {"type", "opaque_type"} and child.children and child.children[0].tag == "field":
            fields = [(f.value, f.children[0].value) for f in child.children[:-1]]
            raw_types[child.value] = {"fields": fields}
            low_fields = [
                replace(f, children=(replace(f.children[0], value=_lower_type_name(f.children[0].value)),))
                for f in child.children[:-1]
            ]
            type_and_other_items.append(replace(child, children=(*low_fields, child.children[-1])))
        elif child.tag == "fn":
            user_fn_nodes.append(child)
        else:
            if child.tag in {"type", "adt", "refine"}:
                raw_types[child.value] = {}
            type_and_other_items.append(child)

    synth_type_nodes: list[Node] = []
    synth_fn_nodes: list[Node] = []
    for pol, pspec in policies.items():
        cap_info = raw_types.get(pspec.capability)
        require(At(1, 1), cap_info is not None and "size" in cap_info,
                f"policy {pol} references unknown capability {pspec.capability}", "POLICY")
        for durable in (False, True):
            if durable and not pspec.finish_after_revocation:
                continue
            d_name = _decision_record_name(pol, durable)
            d_fields = (("viewer", "u32"), ("doc_id", "u32")) + ((("version", "u32"),) if durable else ())
            d_src = f"type {d_name} = {{" + ", ".join(f"{k}: {v}" for k, v in d_fields) + "} valid true"
            d_node = parse(d_src, fragment="types", domain=True).children[0]
            synth_type_nodes.append(d_node)
            synthesized_names.add(d_name)
        for fn_src in _synthesize_policy_fn_sources(pol, pspec, cap_info):
            fn_node = parse(fn_src, "rust", fragment="module", domain=True).children[0]
            synth_fn_nodes.append(fn_node)
            synthesized_names.add(fn_node.value)

    fn_raw_headers: dict[str, dict] = {}
    for fn_n in user_fn_nodes:
        p_list = [(p.value, p.children[0].value) for p in fn_n.children if p.tag == "param"]
        res_k = next(p.children[0].value for p in fn_n.children if p.tag == "result")
        fn_raw_headers[fn_n.value] = {"params": p_list, "result": res_k}

    analyzer = _GuardAnalyzer(policies, raw_types, fn_raw_headers)
    lowered_user_fns = [analyzer.check_and_lower_function(fn_n) for fn_n in user_fn_nodes]

    # Place grants first, then types (including synthesized decision types), then synthesized & user fns, then remaining items
    grants = [n for n in type_and_other_items if n.tag == "grant"]
    non_grants_types = [n for n in type_and_other_items if n.tag in {"type", "adt", "refine", "opaque_type", "cap", "provider", "arena"}]
    rest_items = [n for n in type_and_other_items if n.tag not in {"grant", "type", "adt", "refine", "opaque_type", "cap", "provider", "arena"}]

    merged = (*grants, *non_grants_types, *synth_type_nodes, *synth_fn_nodes, *lowered_user_fns, *rest_items)
    return Node(ast.tag, ast.at, ast.value, merged), policies, synthesized_names


@dataclass(frozen=True)
class UnifiedPipelineStage:
    name: str
    handler_name: str
    param_name: str
    in_type: str
    out_type: str
    queue: int
    workers: int
    eval_bound: int
    nonblocking: bool


@dataclass(frozen=True)
class UnifiedPipelinePlan:
    name: str
    drain_ms: int
    stages: tuple[UnifiedPipelineStage, ...]
    wait_proof: dict
    _catalogue: object

    def describe(self) -> dict:
        return {
            "pipeline": self.name,
            "drain_ms": self.drain_ms,
            "wait_graph": self.wait_proof,
            "stages": [
                {
                    "name": s.name,
                    "handler": s.handler_name,
                    "in_type": s.in_type,
                    "out_type": s.out_type,
                    "queue": s.queue,
                    "workers": s.workers,
                    "eval_bound": s.eval_bound,
                    "nonblocking": s.nonblocking,
                }
                for s in self.stages
            ],
        }

    def run_batch(self, items: list[object], *, wasm: bool = False) -> dict:
        """Execute `items` through all verified bounded channels & stage worker pools, preserving admission sequence order."""
        k_stages = len(self.stages)
        channels = [
            BoundedChannel(f"{self.name}_{st.name}", st.queue)
            for st in self.stages
        ]
        collector = SequenceOrderedCollector(max(len(items), 1) * 2)
        wasm_images = {
            st.handler_name: Image(self._catalogue, st.handler_name)
            for st in self.stages
        } if wasm else {}
        errors: list[BaseException] = []

        def offer_with_backpressure(ch: BoundedChannel, item: object, seq: int | None = None):
            deadline = time.monotonic() + max(self.drain_ms / 1000.0, 2.0)
            while True:
                res = ch.offer(item, seq=seq)
                if res["status"] == "accepted":
                    return res["seq"]
                if res["status"] == "closed":
                    raise RuntimeError(f"channel {ch.name} unexpectedly closed")
                if time.monotonic() > deadline:
                    raise Diagnostic("FUEL", At(1, 1), f"pipeline channel {ch.name} backpressure drain timeout")
                time.sleep(0.001)

        def make_worker(stage_idx: int):
            st = self.stages[stage_idx]
            in_ch = channels[stage_idx]
            out_ch = channels[stage_idx + 1] if stage_idx + 1 < k_stages else None
            fn_obj = self._catalogue.functions[st.handler_name]

            def _loop():
                while True:
                    job = in_ch.take()
                    if job is None:
                        return
                    seq, payload = job
                    try:
                        arg_map = {st.param_name: deepcopy(payload)}
                        if wasm:
                            ans = wasm_images[st.handler_name].run(arg_map)
                        else:
                            ans = Machine(self._catalogue.types, self._catalogue.functions, fuel=st.eval_bound).run(
                                fn_obj, arg_map
                            )
                        if out_ch is not None:
                            offer_with_backpressure(out_ch, ans, seq=seq)
                        else:
                            collector.put(seq, ans)
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)
                        return
                    finally:
                        in_ch.mark_settled()

            return _loop

        pools: list[list[Thread]] = [
            [Thread(target=make_worker(idx)) for _ in range(st.workers)]
            for idx, st in enumerate(self.stages)
        ]
        for pool in pools:
            for t in pool:
                t.start()

        try:
            for item in items:
                offer_with_backpressure(channels[0], item)
        finally:
            # Ordered upstream-to-downstream drain (`language.md` §11.4): seal ch_i -> join pool_i -> seal ch_{i+1}
            for idx, pool in enumerate(pools):
                channels[idx].seal()
                for t in pool:
                    t.join(timeout=max(self.drain_ms / 1000.0, 2.0))

        if errors:
            raise errors[0]

        snapshots = [ch.snapshot() for ch in channels]
        for snap in snapshots:
            if snap["queued"] != 0 or snap["active"] != 0 or snap["accepted"] != len(items) or snap["settled"] != len(items):
                raise RuntimeError(f"pipeline channel accounting violation: {snap}")
        if len(collector.collected) != len(items):
            raise RuntimeError(f"collector received {len(collector.collected)} of {len(items)} items")

        return {
            "pipeline": self.name,
            "items_processed": len(items),
            "outputs": list(collector.collected),
            "channels": snapshots,
            "wasm": wasm,
            "clean_shutdown": True,
        }


def compile_unified_pipeline(node: Node, catalogue, raw_fn_nodes: dict[str, Node]) -> UnifiedPipelinePlan:
    """Verify stage work bounds, pure value isolation, inter-stage type safety, and wait-graph acyclicity."""
    pipe_name = node.value
    drain_n, *items = node.children
    drain_ms = int(drain_n.value)
    require(drain_n, 0 <= drain_ms <= 60000, "drain_ms must be 0 to 60000", "BOUND")

    stage_nodes = [it for it in items if it.tag == "pipeline_stage"]
    wait_nodes = [it for it in items if it.tag == "pipeline_wait"]
    require(node, len(stage_nodes) >= 1, f"pipeline {pipe_name} requires at least one stage", "SHUTDOWN")

    seen_names = {pipe_name, "owner", "collector"}
    stages: list[UnifiedPipelineStage] = []
    nonblocking_stages: set[str] = set()

    for st_n in stage_nodes:
        st_name = st_n.value
        require(st_n, st_name not in seen_names, f"duplicate or reserved pipeline stage {st_name}", "NAME")
        seen_names.add(st_name)
        fn_n, q_n, w_n = st_n.children
        fn_name = fn_n.value
        queue = int(q_n.value)
        workers = int(w_n.value)
        require(q_n, 1 <= queue <= 1024, "stage queue must be 1 to 1024", "BOUND")
        require(w_n, 1 <= workers <= 16, "stage workers must be 1 to 16", "BOUND")

        fn_obj = catalogue.functions.get(fn_name)
        require(fn_n, fn_obj is not None, f"unknown pipeline stage handler {fn_name}", "LINK")
        require(fn_n, not catalogue.records[fn_name].get("replacement"),
                f"pipeline stage handler {fn_name} is deprecated", "DEPRECATED")
        require(fn_n, not fn_obj.loan, f"pipeline stage {st_name} ({fn_name}) cannot borrow a capability", "ISOLATION")
        require(fn_n, "!" not in fn_obj.kind and len(fn_obj.params) == 1,
                f"pipeline stage {st_name} ({fn_name}) must be a total single-argument value transform", "TYPE")
        bound = work_bound(catalogue.types, catalogue.functions, fn_name)
        require(fn_n, bound <= 100000, f"{fn_name} exceeds the 100000 evaluation budget", "BOUND")

        p_name, in_type = fn_obj.params[0]
        out_type = fn_obj.kind
        if stages:
            prev = stages[-1]
            require(
                st_n,
                prev.out_type == in_type,
                f"pipeline stage '{st_name}' expects {in_type}, but upstream stage '{prev.name}' produces {prev.out_type}",
                "TYPE",
            )

        raw_ast = raw_fn_nodes.get(fn_name)
        is_nb = bool(raw_ast and any(c.tag == "nonblocking" for c in raw_ast.children))
        if is_nb:
            nonblocking_stages.add(st_name)

        stages.append(
            UnifiedPipelineStage(st_name, fn_name, p_name, in_type, out_type, queue, workers, bound, is_nb)
        )

    require(node, sum(s.workers for s in stages) <= 32, "at most 32 workers per pipeline", "BOUND")

    graph_nodes = ["owner", *(s.name for s in stages), "collector"]
    edges: list[WaitEdge] = []
    for idx, st in enumerate(stages):
        edges.append(WaitEdge("owner", st.name, f"ordered drain join({st.name})"))
        if not st.nonblocking:
            nxt = stages[idx + 1].name if idx + 1 < len(stages) else "collector"
            edges.append(WaitEdge(st.name, nxt, f"forward channel handoff to {nxt}"))

    for wn in wait_nodes:
        edges.append(WaitEdge(wn.value, wn.children[0].value, f"explicit wait {wn.value} -> {wn.children[0].value}"))

    wait_proof = prove_wait_graph_acyclic(graph_nodes, edges, nonblocking_nodes=nonblocking_stages)
    return UnifiedPipelinePlan(pipe_name, drain_ms, tuple(stages), wait_proof, catalogue)


def compile_module_platform(
    catalogue,
    ast: Node,
    closing: dict[int, int],
    *,
    raw_fn_nodes: dict[str, Node],
    previous=None,
    base_catalogue=None,
) -> None:
    """Compile and prove all `persist`, `migrate`, `scope`, and `pipeline` declarations in a unified `.daj` module."""
    for p_node in (c for c in ast.children if c.tag == "persist_decl"):
        em = _Emitter(closing)
        em.emit_platform_decl(p_node)
        p_src = "\n".join("  " * ln.indent + ln.text for ln in em.lines) + "\n"
        plan = compile_storage(p_src, catalogue)
        cap_name = plan.layout.capability
        require(p_node, cap_name not in catalogue.storage_plans, f"duplicate persist declaration for {cap_name}", "NAME")
        catalogue.storage_plans[cap_name] = plan
        catalogue.storage_sources[cap_name] = p_src
        catalogue.ctx.platform_storage.append(plan)

    for m_node in (c for c in ast.children if c.tag == "migrate_decl"):
        em = _Emitter(closing)
        em.emit_platform_decl(m_node)
        m_src = "\n".join("  " * ln.indent + ln.text for ln in em.lines) + "\n"
        old_cap = m_node.children[0].value.split(".")[0]
        new_cap = m_node.children[1].value.split(".")[0]
        require(m_node, new_cap in catalogue.storage_sources,
                f"target capability {new_cap} in migrate has no persist declaration in this module", "MIGRATE")
        new_storage_src = catalogue.storage_sources[new_cap]
        if old_cap in catalogue.storage_sources:
            old_cat = catalogue
            old_storage_src = catalogue.storage_sources[old_cap]
        elif previous is not None and old_cap in getattr(previous, "storage_sources", {}):
            old_cat = previous
            old_storage_src = previous.storage_sources[old_cap]
        elif base_catalogue is not None and old_cap in getattr(base_catalogue, "storage_sources", {}):
            old_cat = base_catalogue
            old_storage_src = base_catalogue.storage_sources[old_cap]
        else:
            raise Diagnostic("MIGRATE", m_node.at,
                             f"source capability {old_cap} in migrate requires a persist declaration in module or base/previous catalogue")
        m_plan = compile_migration(m_src, old_cat, old_storage_src, catalogue, new_storage_src)
        catalogue.migration_plans.append(m_plan)
        catalogue.ctx.platform_migrations.append(m_plan)

    for s_node in (c for c in ast.children if c.tag == "scope_decl"):
        em = _Emitter(closing)
        em.emit_platform_decl(s_node)
        s_src = "\n".join("  " * ln.indent + ln.text for ln in em.lines) + "\n"
        s_plan = compile_scope(s_src, catalogue, wasm=False)
        require(s_node, s_plan.name not in catalogue.scope_plans, f"duplicate scope {s_plan.name}", "NAME")
        catalogue.scope_plans[s_plan.name] = s_plan
        catalogue.ctx.platform_scopes.append(s_plan)

    for pl_node in (c for c in ast.children if c.tag == "pipeline_decl"):
        require(pl_node, pl_node.value not in catalogue.pipeline_plans, f"duplicate pipeline {pl_node.value}", "NAME")
        pl_plan = compile_unified_pipeline(pl_node, catalogue, raw_fn_nodes)
        catalogue.pipeline_plans[pl_plan.name] = pl_plan
        catalogue.ctx.platform_scopes.append(pl_plan)

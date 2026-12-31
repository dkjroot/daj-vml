"""Persistent content-addressed proof cache (`vision/core.md` §10 & `language.md` §9.1).

Keyed strictly on modular verification dependencies:
  - `contract_revision`: typed declaration signature, pre/postconditions, frame & attributes
  - `body_revision`: typed Core implementation body
  - `callee_contracts`: ONLY direct callees' *contract* revisions (never callee bodies!),
    so changing a helper's implementation body without altering its contract produces
    zero invalidations for callers
  - `type_revs`: revisions of all nominal/capability `Domain` definitions referenced
  - `toolchain_pin`: `(PROOF_RULE_VERSION, z3.get_version_string(), rlimit)`
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import time
from tempfile import NamedTemporaryFile
import z3

from core_ir import Domain, Function, type_name, walk
from discovery import digest, revision
import domain_proof
from domain_run import Machine


PROOF_RULE_VERSION = "daj-proof-rules-v1"


def write_cache_json(path: Path, data: dict) -> None:
    """Replace an index atomically, tolerating briefly open Windows handles."""
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    stream = NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(text.encode("utf-8"))
        for delay in (0.01, 0.03, 0.09):
            try:
                tmp.replace(path)
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32):
                    raise
                time.sleep(delay)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def referenced_types(fn: Function, types: dict[str, Domain]) -> dict[str, str]:
    uses = {fn.kind, *(k for _, k in fn.params)}
    roots = (*fn.pre, *fn.post, *((fn.body,) if fn.body is not None else ()))
    for root in roots:
        for expr in walk(root):
            uses.add(expr.kind)
            if expr.op == "construct":
                uses.add(expr.value)
    direct = {
        k
        for t in uses
        for part in type_name(t).split("!")
        if (k := part.split("]")[-1].removeprefix("?")) in types
    }
    # Expand transitive field types
    queue = list(direct)
    while queue:
        cur = queue.pop()
        dom = types[cur]
        if dom.base and dom.base in types and dom.base not in direct:
            direct.add(dom.base)
            queue.append(dom.base)
        for _, fk in dom.fields:
            base = type_name(fk).split("]")[-1].removeprefix("?")
            if base in types and base not in direct:
                direct.add(base)
                queue.append(base)
    return {name: revision(types[name]) for name in sorted(direct)}


def referenced_callees(fn: Function, headers: dict[str, Function]) -> dict[str, str]:
    if fn.body is None:
        return {}
    called = sorted({e.value for e in walk(fn.body) if e.op == "call" and e.value in headers})
    return {name: revision(replace(headers[name], body=None)) for name in called}


def compute_proof_key(fn: Function, types: dict[str, Domain], headers: dict[str, Function],
                      *, rlimit: int = 0, recursion_info: dict | None = None,
                      tier1: bool = False) -> tuple[str, dict]:
    header_rev = revision(replace(fn, body=None))
    body_rev = revision(fn.body) if fn.body is not None else ""
    callee_revs = referenced_callees(fn, headers)
    type_revs = referenced_types(fn, types)
    components: dict = {
        "rule_version": PROOF_RULE_VERSION,
        "z3_version": z3.get_version_string(),
        "rlimit": int(rlimit),
        "function": fn.name,
        "contract_rev": header_rev,
        "body_rev": body_rev,
        "callee_contracts": callee_revs,
        "type_revs": type_revs,
    }
    if tier1 or fn.tier1:
        components["verification_tier"] = "tier1_safety"
    if recursion_info is not None:
        scc_names = sorted(recursion_info["scc"])
        components["recursion_scc"] = {
            "members": {m: revision(replace(headers[m], body=None)) for m in scc_names if m in headers},
            "measures": {m: revision(expr) for m, expr in sorted(recursion_info["measures"].items())},
            "tail_only": bool(recursion_info.get("tail_only", False)),
            "max_stack_depth": int(recursion_info.get("max_stack_depth", 512)),
            "require_stack_bound": bool(recursion_info.get("require_stack_bound", False)),
        }
    return digest(components), components


class ProofCache:
    """Disk-backed content-addressed verification cache with modular invalidation telemetry."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._index_path = self.cache_dir / "latest_by_fn.json"
        self.hits = 0
        self.misses = 0
        self.invalidations = 0
        self.solver_calls = 0

    def _entry_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def lookup_raw(self, key: str) -> dict | None:
        p = self._entry_path(key)
        if not p.exists():
            return None
        self.hits += 1
        return dict(json.loads(p.read_text(encoding="utf-8"))["report"])

    def store_raw(self, key: str, report: dict) -> None:
        p = self._entry_path(key)
        write_cache_json(p, {"proof_key": key, "report": report})

    def _load_index(self) -> dict[str, dict]:
        if not self._index_path.exists():
            return {}
        return json.loads(self._index_path.read_text(encoding="utf-8"))

    def _save_index(self, index: dict[str, dict]) -> None:
        write_cache_json(self._index_path, index)

    def explain_invalidation(self, fn_name: str, components: dict) -> list[str]:
        index = self._load_index()
        prior = index.get(fn_name)
        if prior is None:
            return []
        reasons: list[str] = []
        for field in (
            "contract_rev", "body_rev", "callee_contracts", "type_revs",
            "verification_tier", "recursion_scc", "rlimit", "rule_version",
        ):
            if prior.get(field) != components.get(field):
                reasons.append(field)
        return reasons

    def verify(self, fn: Function, types: dict[str, Domain], headers: dict[str, Function],
               implementations: dict[str, Function], *, timeout_ms: int = 5000, rlimit: int = 0,
               recursion_info: dict | None = None, tier1: bool = False) -> dict:
        key, components = compute_proof_key(
            fn, types, headers, rlimit=rlimit, recursion_info=recursion_info, tier1=tier1
        )
        path = self._entry_path(key)
        if path.exists():
            cached_payload = json.loads(path.read_text(encoding="utf-8"))
            report = dict(cached_payload["report"])
            rec_measures = dict(recursion_info["measures"]) if recursion_info is not None else None
            rec_sccs = (
                {k: frozenset(recursion_info["scc"]) for k in recursion_info["scc"]}
                if recursion_info is not None else None
            )
            fn_replay = replace(fn, tier1=True) if ((tier1 or fn.tier1) and not fn.tier1) else fn
            Machine(
                types,
                implementations,
                fuel=6_000_000,
                rec_measures=rec_measures,
                rec_sccs=rec_sccs,
            ).run(fn_replay, report["sample"])
            self.hits += 1
            report.update(proof="cached", proof_key=key, solver_calls=0, invalidation_reasons=[])
            return report

        reasons = self.explain_invalidation(fn.name, components)
        if reasons:
            self.invalidations += 1
        self.misses += 1
        self.solver_calls += 1

        t0 = time.perf_counter()
        report = domain_proof.verify(
            fn, types, headers, timeout_ms, implementations=implementations,
            recursion_info=recursion_info, tier1=tier1,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        stored = {
            "proof_key": key,
            "components": components,
            "elapsed_ms": elapsed_ms,
            "report": report,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
        tmp.replace(path)

        index = self._load_index()
        index[fn.name] = components
        self._save_index(index)

        out = dict(report)
        out.update(proof="checked", proof_key=key, solver_calls=1, invalidation_reasons=reasons)
        return out

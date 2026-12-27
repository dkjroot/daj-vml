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
import z3

from core_ir import Domain, Function, type_name, walk
from discovery import digest, revision
import domain_proof
from domain_run import Machine


PROOF_RULE_VERSION = "daj-proof-rules-v1"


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
                      *, rlimit: int = 0) -> tuple[str, dict]:
    header_rev = revision(replace(fn, body=None))
    body_rev = revision(fn.body) if fn.body is not None else ""
    callee_revs = referenced_callees(fn, headers)
    type_revs = referenced_types(fn, types)
    components = {
        "rule_version": PROOF_RULE_VERSION,
        "z3_version": z3.get_version_string(),
        "rlimit": int(rlimit),
        "function": fn.name,
        "contract_rev": header_rev,
        "body_rev": body_rev,
        "callee_contracts": callee_revs,
        "type_revs": type_revs,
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

    def _load_index(self) -> dict[str, dict]:
        if not self._index_path.exists():
            return {}
        return json.loads(self._index_path.read_text(encoding="utf-8"))

    def _save_index(self, index: dict[str, dict]) -> None:
        tmp = self._index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
        tmp.replace(self._index_path)

    def explain_invalidation(self, fn_name: str, components: dict) -> list[str]:
        index = self._load_index()
        prior = index.get(fn_name)
        if prior is None:
            return []
        reasons: list[str] = []
        for field in ("contract_rev", "body_rev", "callee_contracts", "type_revs", "rlimit", "rule_version"):
            if prior.get(field) != components.get(field):
                reasons.append(field)
        return reasons

    def verify(self, fn: Function, types: dict[str, Domain], headers: dict[str, Function],
               implementations: dict[str, Function], *, timeout_ms: int = 5000, rlimit: int = 0) -> dict:
        key, components = compute_proof_key(fn, types, headers, rlimit=rlimit)
        path = self._entry_path(key)
        if path.exists():
            cached_payload = json.loads(path.read_text(encoding="utf-8"))
            report = dict(cached_payload["report"])
            # Replay stored witness sample on Machine to ensure runtime soundness
            Machine(types, implementations).run(fn, report["sample"])
            self.hits += 1
            report.update(proof="cached", proof_key=key, solver_calls=0, invalidation_reasons=[])
            return report

        reasons = self.explain_invalidation(fn.name, components)
        if reasons:
            self.invalidations += 1
        self.misses += 1
        self.solver_calls += 1

        t0 = time.perf_counter()
        report = domain_proof.verify(fn, types, headers, timeout_ms, implementations=implementations)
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

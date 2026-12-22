"""Build an offline, acyclic collection of verified pure Core components."""

from copy import deepcopy
from dataclasses import asdict, dataclass
from types import MappingProxyType

import z3

from checker import ARITIES, NON_CORE_CALLS
from admission import admit_snapshot, require_current
from discovery import describe_match, digest, executable_id, revision, signature
from execute import execute
from impl_verify import replay_failure, verify
from library_io import review_entry
from lower_contract import lower as contract
from lower_program import dependencies, lower
from parser import parse
from tree import At, Diagnostic


def declaration(text, style="rust"):
    module = parse(text, style)
    if any(part.tag == "block" for fn in module.children for part in fn.children):
        raise Diagnostic("FIXED", module.at, "expected a separate declaration without a body")
    return contract(module)


@dataclass(frozen=True)
class Source:
    spec: str
    body: str
    purpose: str
    gap: str
    style: str = "rust"
    spec_style: str = "rust"
    decision: str = ""
    reason: str = ""
    parts: str = ""

    def review(self, name):
        return review_entry(name, dict(decision=self.decision, reason=self.reason, parts=self.parts),
                            component=True)

    def __post_init__(self):
        if (not all(isinstance(s, str) and s.strip() for s in (self.spec, self.body, self.purpose, self.gap))
                or self.style not in ("rust", "original") or self.spec_style not in ("rust", "original")):
            raise ValueError("expected declaration, implementation, purpose, gap and valid spellings")


def resolve(module, programs):
    imports = []
    for name in dependencies(module):
        if name not in programs:
            raise Diagnostic("LINK", module.at, f"unregistered component {name}")
        imports.append(programs[name].contract)
    return lower(module, imports=imports)


def _linked_proof(program, approved, programs, *, timeout_ms):
    """Only the linker may promote a conditional proof using verified dependencies."""
    for required in program.imports:
        linked = programs.get(required.name)
        if linked is None or linked.contract != required:
            raise Diagnostic("LINK", required.at, f"unverified revision of {required.name}")
    report = verify(program, approved, timeout_ms=timeout_ms)
    if report["status"] == "open" and program.imports:
        failure = replay_failure(program, report["issue"], links=programs)
        if failure:
            report.update(status="failed", execution=failure)
    if report["status"] == "conditional":
        sample = report.pop("sample")
        try:
            execute(program, sample, links=programs, fuel=200000)
        except Diagnostic as exc:
            report.update(status="open", issue=dict(code="REPLAY", message=exc.message))
        else:
            report.update(status="verified", replayed=sample)
    return report


class Library:
    """Each build produces a new snapshot. Never trust a saved 'verified' flag."""

    def __init__(self, sources=(), *, base=None, timeout_ms=15000, _reload=False):
        previous = base._sources if base else {}
        items = dict(previous)
        changed = set()
        for source in sources:
            spec = declaration(source.spec, source.spec_style)
            if not _reload or source.decision or source.reason or source.parts:
                source.review(spec.name)
            if spec.name in changed or spec.name in ARITIES or spec.name in NON_CORE_CALLS:
                raise Diagnostic("NAME", spec.at, f"duplicate or reserved component {spec.name}")
            changed.add(spec.name)
            items[spec.name] = source
        if not items:
            raise ValueError("empty library")

        programs, records, copies, samples = {}, {}, {}, {}
        toolchain = {"rules": "pure-core-5", "z3": z3.get_version_string()}
        active = set()

        def register(name):
            if name in programs:
                return
            if name in active:
                raise Diagnostic("CYCLE", At(1, 1), f"recursive dependency on {name}")
            if name not in items:
                raise Diagnostic("LINK", At(1, 1), f"unregistered component {name}")
            active.add(name)
            item = items[name]
            approved = declaration(item.spec, item.spec_style)
            module = parse(item.body, item.style)
            for target in dependencies(module):
                register(target)
            program = resolve(module, programs)
            if program.contract != approved:
                raise Diagnostic("FIXED", module.at, f"{name} differs from its approved declaration")
            identity = executable_id(program)
            if identity in copies:
                raise Diagnostic("COPY", module.at, f"{name} copies {copies[identity]}. Import it instead.")

            # Reuse proof evidence only within this process and only when the
            # checked body, annotations and every direct contract are identical.
            reused = base is not None and base._programs.get(name) == program
            if reused:
                sample = base._samples[name]
                execute(program, sample, links=programs, fuel=200000)
            else:
                proof = _linked_proof(program, approved, programs, timeout_ms=timeout_ms)
                if proof["status"] != "verified":
                    issue = proof["issue"]
                    at = At(issue.get("line", 1), issue.get("column", 1))
                    code = "UNKNOWN" if proof["status"] == "open" else "REJECTED"
                    raise Diagnostic(code, at, f"{name} {issue['code']}. {issue['message']}")
                sample = proof["replayed"]

            pins = {s.name: records[s.name]["revision"] for s in program.imports}
            interface = revision(approved)
            core = revision(program)
            key = digest([core, toolchain])
            records[name] = dict(name=name, purpose=item.purpose, gap=item.gap,
                                 review=item.review(name) if item.decision else dict(decision="unreviewed"),
                                 contract=interface, proof_key=key, imports=pins,
                                 revision=digest([core, pins]), search=[], toolchain=toolchain,
                                 proof="reused" if reused else "checked")
            programs[name], copies[identity], samples[name] = program, name, sample
            active.remove(name)

        for name in sorted(items):
            register(name)
        admit_snapshot(programs, records, base, timeout_ms=min(timeout_ms, 3000))
        self._sources = MappingProxyType({name: items[name] for name in programs})
        self._programs = MappingProxyType(programs)
        self._samples = samples
        self._records = records
        self.snapshot = digest([(k, r["revision"], r["replacement"]) for k, r in sorted(records.items())])

    @property
    def records(self):
        return deepcopy(self._records)

    def sources(self):
        return [asdict(s) for s in self._sources.values()]

    def interface(self, name):
        if name not in self._sources:
            raise Diagnostic("LINK", At(1, 1), f"unregistered component {name}")
        item = self._sources[name]
        return dict(deepcopy(self._records[name]), spec=item.spec, style=item.spec_style)

    def find(self, wanted):
        matches = []
        for name, program in self._programs.items():
            if signature(wanted) == signature(program.contract):
                record = self._records[name]
                matches.append(dict(name=name, revision=record["revision"], replacement=record["replacement"],
                                    contract=record["contract"], purpose=self._sources[name].purpose,
                                    **describe_match(wanted, program.contract)))
        return sorted(matches, key=lambda m: (bool(m["replacement"]), m["status"] != "compatible", m["name"]))

    def prove(self, module, approved, *, timeout_ms=15000):
        return self.link(module, approved, timeout_ms=timeout_ms)[2]

    def link(self, module, approved, *, timeout_ms=15000):
        """Return the exact program, immutable link environment and proof report together."""
        program = resolve(module, self._programs)
        require_current(program, self._records)
        report = _linked_proof(program, approved, self._programs, timeout_ms=timeout_ms)
        report.update(snapshot=self.snapshot,
                      imports={s.name: self._records[s.name]["revision"] for s in program.imports})
        return program, self._programs, report

    def run(self, name, inputs, *, fuel=10000):
        if name not in self._programs:
            raise Diagnostic("LINK", At(1, 1), f"unregistered component {name}")
        if replacement := self._records[name]["replacement"]:
            raise Diagnostic("DEPRECATED", At(1, 1), f"{name} is deprecated. Use {replacement}.")
        return execute(self._programs[name], inputs, links=self._programs, fuel=fuel)

"""Explicit runtime checks `check(e)`, draft vs release builds, and transitive `@notrap` proofs (language.md §§6.8, 8.3)."""

from dataclasses import replace
import re

from core_check import validate
from domain_core import Checker
from domain_library import function as parse_domain_fn
from domain_proof import verify as verify_domain_fn
from domain_run import Machine
from one_wasm import Image
from testing import _base_types
from tree import At, Diagnostic


class CheckedBuildManager:
    """Manages draft vs release builds with explicit `check(...)` trap accounting and `@notrap` call-graph proofs."""

    def __init__(self, types: dict | None = None):
        self.types = dict(_base_types(None)) if types is None else dict(types)
        self.functions: dict[str, object] = {}
        self.headers: dict[str, object] = {}
        self.records: dict[str, dict] = {}
        self.trap_profiles: dict[str, dict] = {}
        self.snapshot = "checked-build"

    def build(self, source: str, *, draft: bool = False) -> dict:
        """Compile a function in draft or release mode, tracking `check(...)` sites and proving `@notrap`."""
        has_notrap = bool(re.search(r"@notrap\b", source))
        has_guaranteed = bool(re.search(r"@guaranteed\b", source))

        # Locate every explicit `check(cond)` call in the body.
        check_re = re.compile(r"\bcheck\(([^()]+(?:\([^()]*\)[^()]*)*)\)")
        check_exprs = check_re.findall(source)
        explicit_checks = len(check_exprs)

        if explicit_checks > 0 and "RuntimeTrap" not in self.types:
            from domain_core import typed_domain
            from parser import parse
            self.types["RuntimeTrap"] = typed_domain(
                parse("type RuntimeTrap = check_failed", fragment="types", domain=True).children[0],
                self.types,
            )
            self.types["CheckProof"] = typed_domain(
                parse("type CheckProof = u8 valid it == 1", fragment="types", domain=True).children[0],
                self.types,
            )

        # In release mode:
        # - If `@notrap` or `@guaranteed` (or infallible signature without `!`), EVERY `check(cond)` must be
        #   proved unreachable on false (`cond` always true!), OR rejected in release builds (`language.md` §6.8)!
        # In draft mode:
        # - Unproved `check(cond)` or unproved postconditions compile to safe runtime checks (`guaranteed=False`,
        #   `may_trap=True`), allowing agents to iterate before supplying the full proof!
        lowered = source
        if explicit_checks > 0:
            idx = 0
            while m := check_re.search(lowered):
                cond_s = m.group(1).strip()
                idx += 1
                if not draft:
                    # Release mode: require Z3 proof that `cond_s` holds at this point via `CheckProof`!
                    repl = f"if {cond_s} {{ true }} else {{ let chk{idx}: CheckProof = CheckProof(0); u8(chk{idx}) == 1 }}"
                else:
                    # Draft mode: keep pure boolean evaluation without static proof failure; runtime enforces trap!
                    repl = f"({cond_s})"
                lowered = lowered[:m.start()] + repl + lowered[m.end():]

        node = parse_domain_fn(lowered, body=True)
        chk = Checker(self.types, self.headers)
        fn = chk.function(node)
        used = {k: self.headers[k] for k in chk.calls}
        validate(fn, self.types, used)

        # Check transitive callee trap risk!
        trapping_callees = [c for c in sorted(chk.calls) if self.trap_profiles.get(c, {}).get("may_trap", False)]
        infallible_sig = "!" not in fn.kind and not fn.atomic

        if not draft and (has_notrap or has_guaranteed or infallible_sig) and trapping_callees:
            raise Diagnostic(
                "E-TRAP-RISK",
                fn.at,
                f"release build of {fn.name} cannot guarantee @notrap: calls potentially trapping helper(s) {trapping_callees}",
            )

        proof_report = None
        unproved_reason = None
        try:
            proof_report = verify_domain_fn(fn, self.types, used, 5000, implementations=self.functions)
        except Diagnostic as exc:
            if not draft:
                if exc.code == "INVALID" and "CheckProof" in exc.message:
                    diag = Diagnostic(
                        "E-UNPROVED-CHECK",
                        exc.at,
                        f"release build rejected unproved check(...) in {fn.name}; prove condition or compile with --draft",
                    )
                    if hasattr(exc, "witness"):
                        diag.witness = exc.witness
                    raise diag from exc
                raise
            # Draft mode: record unproved obligation for runtime check enforcement!
            unproved_reason = f"{exc.code}: {exc.message}"

        may_trap = bool(trapping_callees) or (draft and (explicit_checks > 0 or unproved_reason is not None))
        notrap_proved = (not may_trap) and (proof_report is not None)
        guaranteed = notrap_proved and infallible_sig

        if not draft and has_notrap and not notrap_proved:
            raise Diagnostic("E-NOTRAP", fn.at, f"could not prove @notrap for {fn.name}")

        self.functions[fn.name] = fn
        self.headers[fn.name] = replace(fn, body=None)
        self.records[fn.name] = {"replacement": None}
        profile = {
            "name": fn.name,
            "mode": "draft" if draft else "release",
            "explicit_checks": explicit_checks,
            "proved_checks_elided": explicit_checks if (not draft and explicit_checks > 0) else 0,
            "may_trap": may_trap,
            "notrap_proved": notrap_proved,
            "guaranteed": guaranteed,
            "trapping_callees": trapping_callees,
            "draft_unproved_obligation": unproved_reason,
        }
        self.trap_profiles[fn.name] = profile

        def run_checked(inputs: dict):
            # In draft mode, evaluate every explicit check condition at entry/runtime and trap cleanly with TRAP_CHECK!
            if draft and explicit_checks > 0:
                for c_expr in check_exprs:
                    probe_src = (
                        f"fn checkprobe({', '.join(f'{k}: {t}' for k, t in fn.params)}) -> r: bool\n"
                        f"  post true\n{{\n  {c_expr}\n}}\n"
                    )
                    p_fn = Checker(self.types, self.headers).function(parse_domain_fn(probe_src, body=True))
                    ok = Machine(self.types, self.functions).run(p_fn, inputs)
                    if not ok:
                        raise Diagnostic("TRAP_CHECK", fn.at, f"explicit check({c_expr}) trapped task safely")
            if not draft:
                return Image(self, fn.name).run(inputs)
            return Machine(self.types, self.functions).run(fn, inputs)

        profile["runner"] = run_checked
        return profile

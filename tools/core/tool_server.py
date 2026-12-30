"""Offline stdio JSON-RPC 2.0 and MCP tool server for the DAJ compiler."""

from dataclasses import replace
import json
from pathlib import Path
import sys

from core_check import validate
from domain_core import Checker, require
from domain_library import Catalogue, function as parse_domain_fn
from domain_proof import verify as verify_domain_fn
from explain import explain_catalogue_entry, explain_source, load_pure_library, render_english
from fmt import detect_kind, format_source
from parser import parse
from persistence import compile_storage
from spec_logic import Inconclusive
from tree import At, Diagnostic
from unified import discover, index, upgrade


SERVER_INFO = {"name": "daj-compiler", "version": "0.28.0"}
DEFAULT_PROTOCOL = "2024-11-05"


def diagnostic_dict(exc: Diagnostic) -> dict:
    issue = dict(code=exc.code, line=exc.at.line, column=exc.at.column, message=exc.message)
    if hasattr(exc, "hint"):
        issue["hint"] = exc.hint
    if hasattr(exc, "before"):
        issue["before"] = exc.before
    if hasattr(exc, "witness"):
        issue["state"] = exc.witness
    return issue


TOOLS = [
    {
        "name": "daj_format",
        "description": "Format Rust-style DAJ source canonically (2-space indent, tight brackets, LF) and verify AST preservation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Rust-style DAJ source text."},
                "fragment": {
                    "type": "string",
                    "enum": ["auto", "module", "types", "block", "proof", "spec", "persist", "scope", "reduce", "tests", "migrate"],
                    "default": "auto",
                },
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_explain",
        "description": "Render a deterministic plain-English and structured explanation of a DAJ declaration, module, persistence mapping, or catalogue entry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ declaration or module source."},
                "name": {"type": "string", "description": "Entry name to explain from a verified catalogue."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
                "with_review": {"type": "boolean", "default": False},
                "timeout_ms": {"type": "integer", "default": 5000},
            },
        },
    },
    {
        "name": "daj_review",
        "description": "Check a pure or One Core DAJ declaration for vacuity, contradictions, undefined clauses, dead error variants, and unintended freedoms before writing code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ function declaration."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
                "length": {"type": "integer", "minimum": 0, "maximum": 8},
                "through": {"type": "integer", "minimum": 0, "maximum": 8},
                "rlimit": {"type": "integer", "minimum": 0, "default": 0},
                "timeout_ms": {"type": "integer", "default": 5000},
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_index",
        "description": "List body-free verified declarations, types, revisions, and deprecation replacements from a local catalogue.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "catalogue": {"type": "string", "description": "Path to One Core catalogue .toml."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
                "include_types": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "daj_find",
        "description": "Search a verified catalogue or pure library by contract, returning equivalent/stronger matches or concrete counterexample gaps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec": {"type": "string", "description": "Target DAJ function declaration without body."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
            },
            "required": ["spec"],
        },
    },
    {
        "name": "daj_verify",
        "description": "Verify a DAJ implementation against an approved declaration or verified catalogue, returning proof counts or a concrete counterexample.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Complete DAJ function, kernel, or unified multi-item module implementation."},
                "against": {"type": "string", "description": "Approved standalone declaration (optional for standalone catalogue functions or unified modules)."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml or unified .daj path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
                "replace": {"type": "string", "description": "Existing catalogue entry name to test-replace without editing files."},
                "draft": {"type": "boolean", "default": False, "description": "Allow unproved runtime check(...) obligations in draft mode."},
                "fast": {"type": "boolean", "default": False, "description": "Run incremental front-end checks immediately and report unproved obligations as open."},
                "include_vir": {"type": "boolean", "default": False, "description": "Include VIR Perceus reuse summaries for verified functions."},
                "timeout_ms": {"type": "integer", "default": 5000},
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_run",
        "description": "Execute a verified DAJ function in Core or compiled Wasm on concrete JSON inputs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "inputs": {"type": "object", "description": "Parameter name -> value mapping."},
                "source": {"type": "string", "description": "Standalone DAJ function or unified multi-item module source."},
                "name": {"type": "string", "description": "Function name to execute from catalogue or unified module."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml or unified .daj path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
                "wasm": {"type": "boolean", "default": False, "description": "Compile via VIR and execute in a fresh Wasmtime instance."},
                "c99": {"type": "boolean", "default": False, "description": "Emit and audit VIR-lowered ISO C99 alongside execution."},
                "draft": {"type": "boolean", "default": False, "description": "Run in draft mode with runtime check(...) traps enabled."},
                "grant": {"type": "string", "description": "Capability type name granted for Wasm execution of an @atomic entry."},
            },
            "required": ["inputs"],
        },
    },
    {
        "name": "daj_persist",
        "description": "Prove a versioned persistence mapping against a verified One Core catalogue and return obligations and SQL plan metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ persist declaration."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_test",
        "description": "Execute inline example clauses and deterministic simulated-capability test blocks (concrete test evidence; optional Wasmtime differential execution).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ declaration/module with example clauses or test blocks."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
                "wasm": {"type": "boolean", "default": False},
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_approve",
        "description": "Mint a content-addressed designer spec-revision approval record, or verify an implementation against an existing approval record.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ specification (to approve) or implementation (when 'approval' is supplied)."},
                "approval": {"type": "object", "description": "Optional approval JSON record to verify 'source' against."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
                "note": {"type": "string", "default": ""},
                "extract_interface": {"type": "boolean", "default": False},
                "timeout_ms": {"type": "integer", "default": 5000},
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_guard",
        "description": "Prove a policy-guarded DAJ access manifest (Guarded[T, P], Secret[T], single-use once Decision[P], DurableDecision[P]) and optionally execute an entry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "manifest": {"type": "string", "description": "Path to guarded access .toml manifest."},
                "run": {"type": "string", "description": "Optional verified function name to execute."},
                "inputs": {"type": "object", "description": "Inputs when 'run' is provided."},
                "wasm": {"type": "boolean", "default": False},
                "timeout_ms": {"type": "integer", "default": 5000},
            },
            "required": ["manifest"],
        },
    },
    {
        "name": "daj_migrate",
        "description": "Prove a Z3-verified atomic SQLite schema migration between two verified catalogues and persistence mappings, optionally applying it to a SQLite database.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ migrate declaration."},
                "old_catalogue": {"type": "string", "description": "Path to source One Core catalogue .toml."},
                "old_storage": {"type": "string", "description": "Source DAJ persist declaration text."},
                "new_catalogue": {"type": "string", "description": "Path to target One Core catalogue .toml."},
                "new_storage": {"type": "string", "description": "Target DAJ persist declaration text."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
                "db": {"type": "string", "description": "Optional SQLite database path to migrate atomically."},
                "wasm": {"type": "boolean", "default": True},
            },
            "required": ["source", "old_catalogue", "old_storage", "new_catalogue", "new_storage"],
        },
    },
    {
        "name": "daj_grammar",
        "description": "Validate and return the published Rust-style v0 llama.cpp GBNF grammar, and optionally test whether a source snippet conforms.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_grammar": {"type": "boolean", "default": False},
                "check_source": {"type": "string", "description": "Optional source snippet to check against DAJ v0 grammar."},
            },
        },
    },
    {
        "name": "daj_corpus",
        "description": "Generate or summarise the Core-deduplicated verified training and Z3-repair corpus (with Stage 0 holdout), or screen a candidate against contract-weakening gaming.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_repairs": {"type": "boolean", "default": False},
                "include_records": {"type": "boolean", "default": False},
                "spec": {"type": "string", "description": "Optional approved spec for anti-gaming screening."},
                "candidate": {"type": "string", "description": "Optional candidate source for anti-gaming screening."},
            },
        },
    },
    {
        "name": "daj_planes",
        "description": "Infer and verify @shared, @host, and @device execution planes for DAJ source or a verified catalogue.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Optional DAJ module source."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
            },
        },
    },
    {
        "name": "daj_canon",
        "description": "Enforce opinionated canonical DAJ discipline and near-miss vocabulary diagnostics, optionally returning mechanically fixed source.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ source text to lint."},
                "file": {"type": "string", "default": "input.daj"},
                "fix": {"type": "boolean", "default": False},
                "catalogue": {"type": "string"},
                "library": {"type": "string"},
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_view",
        "description": "Build a body-free interface view with planes, parameter modes (@value/@ref/@observe), trap risks, and <= 25% token-budget metrics.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Optional standalone DAJ module source."},
                "catalogue": {"type": "string", "description": "Optional One Core catalogue .toml path."},
                "library": {"type": "string", "description": "Optional pure .dajlib or .toml path."},
            },
        },
    },
    {
        "name": "daj_edit",
        "description": "Apply an atomic compiler-assisted structured AST edit (replace_expr, insert_stmt, rename_local, add_invariant, apply_fix).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Original DAJ module source."},
                "operation": {"type": "object", "description": "Structured AST edit operation object."},
                "against": {"type": "string", "description": "Optional approved declaration to verify after edit."},
                "catalogue": {"type": "string"},
                "library": {"type": "string"},
            },
            "required": ["source", "operation"],
        },
    },
    {
        "name": "daj_certify",
        "description": "Generate a .dajcert proof certificate and verify it with the 100% solver-free independent Farkas/refutation checker (optionally cross-checked via the compiled DAJ Wasm Farkas kernel).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ function implementation source."},
                "against": {"type": "string", "description": "Optional approved standalone spec source."},
                "types_source": {"type": "string", "default": "", "description": "Optional nominal type definitions."},
                "certificate": {"type": "object", "description": "Optional existing .dajcert JSON object to solver-free check."},
                "daj_wasm_kernel": {"type": "boolean", "default": False, "description": "Also verify Farkas linear witnesses in compiled DAJ WebAssembly and ISO C99."},
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_proptest",
        "description": "Run spec-derived property-based input generation, big/small-step differential checks, and deterministic counterexample shrinking.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "DAJ function implementation source."},
                "types_source": {"type": "string", "default": ""},
                "count": {"type": "integer", "default": 12, "minimum": 1, "maximum": 64},
            },
            "required": ["source"],
        },
    },
    {
        "name": "daj_bootstrap",
        "description": "Compile and optionally evaluate a DAJ expression or multi-statement let/if/else block through the Z3-verified self-hosted DAJ-in-DAJ Wasm compiler pipeline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "expr": {"type": "string", "description": "DAJ expression or multi-statement let/if/else block source to compile via DAJ-in-DAJ."},
                "block": {"type": "boolean", "default": False, "description": "Compile a whole multi-statement let/if/else block and Wasm module 100% inside verified DAJ."},
                "params": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": "Parameter list as 'name:u32' or 'name:bool' strings.",
                },
                "cases": {
                    "type": "array",
                    "items": {"type": "object"},
                    "default": [],
                    "description": "Optional input objects for Stage1==Stage2==Reference differential execution.",
                },
            },
            "required": ["expr"],
        },
    },
]


class ToolServer:
    def __init__(self, *, default_catalogue: Path | None = None, default_library: Path | None = None):
        self.default_catalogue = default_catalogue.resolve() if default_catalogue else None
        self.default_library = default_library.resolve() if default_library else None
        self._pure_cache: dict[tuple[Path, int], object] = {}
        self._cat_cache: dict[tuple[Path | None, int, Path | None, int], Catalogue] = {}

    def _check_manifest_path(self, raw: str | None, default: Path | None, allowed_suffixes: tuple[str, ...]) -> Path | None:
        if not raw:
            return default
        path = Path(raw).resolve()
        if path.suffix not in allowed_suffixes or not path.is_file():
            raise ValueError(f"expected an existing {'/'.join(allowed_suffixes)} file: {raw}")
        return path

    def _load_pure(self, raw: str | None):
        path = self._check_manifest_path(raw, self.default_library, (".dajlib", ".toml"))
        if path is None:
            return None
        stamp = path.stat().st_mtime_ns
        key = (path, stamp)
        if key not in self._pure_cache:
            self._pure_cache[key] = load_pure_library(path)
        return self._pure_cache[key]

    def _load_catalogue(self, raw_cat: str | None, raw_lib: str | None, *, timeout_ms: int = 10000) -> Catalogue | None:
        cat_path = self._check_manifest_path(raw_cat, self.default_catalogue, (".toml", ".daj"))
        if cat_path is None:
            return None
        lib_path = self._check_manifest_path(raw_lib, self.default_library, (".dajlib", ".toml"))
        pure = self._load_pure(raw_lib)
        cat_stamp = cat_path.stat().st_mtime_ns
        lib_stamp = lib_path.stat().st_mtime_ns if lib_path else 0
        key = (cat_path, cat_stamp, lib_path, lib_stamp)
        if key not in self._cat_cache:
            self._cat_cache[key] = Catalogue.load(cat_path, pure=pure, timeout_ms=max(5000, timeout_ms))
        return self._cat_cache[key]

    def call_tool(self, name: str, args: dict) -> dict:
        if not isinstance(args, dict):
            raise ValueError("tool arguments must be a JSON object")
        if name == "daj_format":
            source = args["source"]
            formatted = format_source(source, fragment=args.get("fragment", "auto"))
            return dict(formatted=formatted, changed=(source != formatted))

        if name == "daj_explain":
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            timeout_ms = int(args.get("timeout_ms", 5000))
            if args.get("name"):
                if cat is None:
                    raise ValueError("daj_explain with 'name' requires 'catalogue'")
                explanation = explain_catalogue_entry(cat, args["name"])
            elif "source" in args:
                explanation = explain_source(args["source"], catalogue=cat,
                                             with_review=bool(args.get("with_review", False)),
                                             timeout_ms=timeout_ms)
            else:
                raise ValueError("supply 'source' or 'name'")
            return dict(english=render_english(explanation), explanation=explanation)

        if name == "daj_review":
            from spec_report import render as render_review
            timeout_ms = int(args.get("timeout_ms", 5000))
            rlimit = int(args.get("rlimit", 0))
            if not 1 <= timeout_ms <= 120000:
                raise Diagnostic("LIMIT", At(1, 1), "timeout must be 1 to 120000 ms")
            report = None
            if not args.get("catalogue") and not rlimit:
                try:
                    from lower_contract import lower as lower_contract
                    from spec_verify import review as run_review
                    contract = lower_contract(parse(args["source"]))
                    report = run_review(contract, length=args.get("length"), through=args.get("through"),
                                        timeout_ms=timeout_ms)
                except Diagnostic:
                    report = None
            if report is None:
                from domain_review import review_source
                cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
                report = review_source(args["source"], catalogue=cat, length=args.get("length"),
                                       through=args.get("through"), timeout_ms=timeout_ms, rlimit=rlimit)
            return dict(status=report["status"], summary=render_review(report), report=report)

        if name == "daj_index":
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            if cat is not None:
                out = dict(snapshot=cat.snapshot, functions=index(cat))
                if args.get("include_types", True):
                    out["types"] = {
                        k: dict(category=v["category"], spec=v["spec"], revision=v["revision"],
                                review=v["review"]["decision"])
                        for k, v in cat.records.items() if v["category"] != "function"
                    }
                return out
            pure = self._load_pure(args.get("library"))
            if pure is None:
                raise ValueError("daj_index requires 'catalogue' or 'library'")
            return dict(functions={k: pure.interface(k) for k in pure.records})

        if name == "daj_find":
            spec = args["spec"]
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            if cat is not None:
                matches = discover(cat, spec)
                return dict(snapshot=cat.snapshot, matches=matches)
            pure = self._load_pure(args.get("library"))
            if pure is None:
                raise ValueError("daj_find requires 'catalogue' or 'library'")
            from library import declaration
            return dict(matches=pure.find(declaration(spec)))

        if name == "daj_verify":
            return self._verify(args)

        if name == "daj_run":
            return self._run(args)

        if name == "daj_persist":
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            if cat is None:
                raise ValueError("daj_persist requires 'catalogue'")
            plan = compile_storage(args["source"], cat)
            return plan.describe()

        if name == "daj_test":
            from testing import run_source
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            pure = self._load_pure(args.get("library"))
            return run_source(args["source"], catalogue=cat, library=pure, wasm=bool(args.get("wasm", False)))

        if name == "daj_approve":
            from approval import approve_spec, verify_against_approval
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            pure = self._load_pure(args.get("library"))
            timeout_ms = int(args.get("timeout_ms", 5000))
            if args.get("approval") is not None:
                if not isinstance(args["approval"], dict):
                    raise ValueError("'approval' must be a JSON object")
                return verify_against_approval(args["source"], args["approval"], catalogue=cat,
                                               library=pure, timeout_ms=timeout_ms)
            return approve_spec(
                args["source"],
                catalogue=cat,
                library=pure,
                note=str(args.get("note", "")),
                extract_interface=bool(args.get("extract_interface", False)),
                timeout_ms=timeout_ms,
            )

        if name == "daj_guard":
            from guarded import GuardedCatalogue
            manifest_path = self._check_manifest_path(args.get("manifest"), None, (".toml",))
            if manifest_path is None:
                raise ValueError("daj_guard requires 'manifest'")
            gcat = GuardedCatalogue.load(manifest_path, timeout_ms=int(args.get("timeout_ms", 5000)))
            if args.get("run"):
                inputs = args.get("inputs")
                if not isinstance(inputs, dict):
                    raise ValueError("daj_guard with 'run' requires 'inputs'")
                return dict(
                    snapshot=gcat.snapshot,
                    name=args["run"],
                    wasm=bool(args.get("wasm", False)),
                    outcome=gcat.run(args["run"], inputs, wasm=bool(args.get("wasm", False))),
                )
            return dict(
                snapshot=gcat.snapshot,
                policies=sorted(gcat.policies),
                verified_functions=sorted(gcat.functions),
            )

        if name == "daj_migrate":
            from migration import compile_migration
            old_cat = self._load_catalogue(args["old_catalogue"], args.get("library"))
            new_cat = self._load_catalogue(args["new_catalogue"], args.get("library"))
            if old_cat is None or new_cat is None:
                raise ValueError("daj_migrate requires 'old_catalogue' and 'new_catalogue'")
            plan = compile_migration(
                args["source"],
                old_cat,
                args["old_storage"],
                new_cat,
                args["new_storage"],
            )
            out = plan.describe()
            if args.get("db"):
                out["applied"] = plan.apply(Path(args["db"]), wasm=bool(args.get("wasm", True)))
            return out

        if name == "daj_grammar":
            from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
            report = validate_gbnf(DAJ_GBNF)
            if args.get("include_grammar", False):
                report["gbnf"] = DAJ_GBNF
            if "check_source" in args and args["check_source"] is not None:
                report["accepted"] = accepts_daj_v0(str(args["check_source"]))
            return report

        if name == "daj_corpus":
            from corpus import build_corpus, reject_gaming_candidate
            if args.get("spec") is not None and args.get("candidate") is not None:
                ok, reason = reject_gaming_candidate(str(args["spec"]), str(args["candidate"]))
                return dict(accepted=ok, reason=reason)
            bundle = build_corpus(include_repairs=bool(args.get("include_repairs", False)))
            if not args.get("include_records", False):
                bundle = {k: v for k, v in bundle.items() if k != "records"}
            return bundle

        if name == "daj_planes":
            from planes import analyze_catalogue_planes, analyze_source_planes
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            if args.get("source"):
                return analyze_source_planes(str(args["source"]), catalogue=cat)
            if cat is None:
                raise ValueError("daj_planes requires 'source' or 'catalogue'")
            return analyze_catalogue_planes(cat)

        if name == "daj_canon":
            from canon_lint import apply_mechanical_fixes, check_canonical_source
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            raw = str(args["source"])
            issues = check_canonical_source(raw, file=str(args.get("file", "input.daj")), catalogue=cat)
            out = {"ok": not issues, "diagnostics": issues}
            if args.get("fix") and issues:
                fixed = apply_mechanical_fixes(raw, issues)
                out["fixed_source"] = fixed
                out["remaining"] = check_canonical_source(fixed, file=str(args.get("file", "input.daj")), catalogue=cat)
            return out

        if name == "daj_view":
            from interface_view import build_interface_view
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            src = str(args["source"]) if args.get("source") is not None else None
            if src is None and cat is None:
                raise ValueError("daj_view requires 'source' or 'catalogue'")
            return build_interface_view(src, catalogue=cat)

        if name == "daj_edit":
            from ast_edit import apply_structured_edit
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            return apply_structured_edit(
                str(args["source"]),
                args["operation"],
                catalogue=cat,
                verify_against=args.get("against"),
            )

        if name == "daj_certify":
            from cert_checker import CertError, check_certificate
            from certificates import generate_certificate
            body_src = str(args["source"])
            spec_src = str(args["against"]) if args.get("against") else None
            types_src = str(args.get("types_source", ""))
            use_daj_kernel = bool(args.get("daj_wasm_kernel", False))
            try:
                cert = args["certificate"] if args.get("certificate") is not None else generate_certificate(
                    body_src, spec_source=spec_src, types_source=types_src
                )
                if use_daj_kernel:
                    from self_hosted_tcb import verify_certificate_with_daj_kernel
                    verdict = verify_certificate_with_daj_kernel(
                        cert, body_src, spec_source=spec_src, types_source=types_src
                    )
                else:
                    verdict = check_certificate(cert, body_src, spec_source=spec_src, types_source=types_src)
                if args.get("certificate") is not None:
                    return verdict
                return {**verdict, "certificate": cert}
            except CertError as exc:
                return {"status": "rejected", "code": exc.code, "message": exc.message}

        if name == "daj_proptest":
            from core_check import validate_rule
            from domain_core import typed_domain
            from proptest import proptest_function
            tmap = {}
            types_src = str(args.get("types_source", ""))
            if types_src.strip():
                for tnode in parse(types_src, fragment="types", domain=True).children:
                    if tnode.tag != "provider":
                        dom = typed_domain(tnode, tmap)
                        validate_rule(dom, tmap)
                        tmap[dom.name] = dom
            fn = Checker(tmap, {}).function(parse(str(args["source"]), domain=True).children[0])
            validate(fn, tmap, {})
            return proptest_function(fn, tmap, {}, count=int(args.get("count", 12)))

        if name == "daj_bootstrap":
            params = []
            for item in args.get("params", []):
                pname, pty = str(item).split(":", 1)
                params.append((pname.strip(), pty.strip()))
            cases = list(args.get("cases", []))
            if bool(args.get("block", False)):
                from self_hosted_tcb import SelfCompileFailure, compile_block_in_daj, verify_block_fixed_point
                try:
                    if cases:
                        return verify_block_fixed_point(str(args["expr"]), params, cases)
                    art1 = compile_block_in_daj(str(args["expr"]), params, stage_mode="core")
                    art2 = compile_block_in_daj(str(args["expr"]), params, stage_mode="wasm")
                    return {
                        "status": "compiled",
                        "result_type": art2.result_type,
                        "let_locals_count": art2.let_locals_count,
                        "wasm_size_bytes": len(art2.wasm_bytes),
                        "stage1_sha256": art1.wasm_sha256,
                        "stage2_sha256": art2.wasm_sha256,
                        "byte_identical": art1.wasm_bytes == art2.wasm_bytes,
                    }
                except SelfCompileFailure as exc:
                    return {"status": "rejected", "code": exc.code, "message": exc.message}
            from bootstrap_host import BootstrapCompileError, compile_expr_in_daj, verify_self_hosting_fixed_point
            try:
                if cases:
                    return verify_self_hosting_fixed_point(str(args["expr"]), params, cases)
                art1 = compile_expr_in_daj(str(args["expr"]), params, stage_mode="core")
                art2 = compile_expr_in_daj(str(args["expr"]), params, stage_mode="wasm")
                return {
                    "status": "compiled",
                    "result_type": art2.result_type,
                    "token_count": len(art2.tokens),
                    "ast_nodes": len(art2.ast_arena),
                    "wasm_size_bytes": len(art2.wasm_bytes),
                    "stage1_sha256": art1.wasm_sha256,
                    "stage2_sha256": art2.wasm_sha256,
                    "byte_identical": art1.wasm_bytes == art2.wasm_bytes,
                }
            except BootstrapCompileError as exc:
                return {"status": "rejected", "code": exc.code, "message": exc.message}

        raise KeyError(f"unknown tool {name!r}")

    def _verify(self, args: dict) -> dict:
        source = args["source"]
        against = args.get("against")
        timeout_ms = int(args.get("timeout_ms", 5000))
        if not 1 <= timeout_ms <= 120000:
            raise Diagnostic("LIMIT", At(1, 1), "timeout must be 1 to 120000 ms")

        kind, tokens = detect_kind(source)
        if tokens[0].text == "kernel":
            if not against:
                raise ValueError("kernel verification requires 'against'")
            from kernel import verify_map
            try:
                checked = verify_map(source, against, timeout_ms=timeout_ms)
                return dict(status="verified", kind="kernel", name=checked.spec.name,
                            report=checked.image.report())
            except Diagnostic as exc:
                return dict(status="rejected", kind="kernel", issue=diagnostic_dict(exc))
            except Inconclusive as exc:
                return dict(status="inconclusive", kind="kernel", reason=str(exc))

        cat_arg = args.get("catalogue")
        replace_name = args.get("replace")
        if replace_name:
            cat_path = self._check_manifest_path(cat_arg, self.default_catalogue, (".toml", ".daj"))
            if cat_path is None:
                raise ValueError("'replace' requires 'catalogue'")
            try:
                base = self._load_catalogue(cat_arg, args.get("library"), timeout_ms=timeout_ms)
                pure = self._load_pure(args.get("library"))
                updated = Catalogue.load(cat_path, override=(replace_name, source),
                                         timeout_ms=timeout_ms, pure=pure, previous=base)
                rec = updated.records[replace_name]
                return dict(status="verified", profile="catalogue_replace", name=replace_name,
                            snapshot=updated.snapshot, checks=rec.get("checks"), sample=rec.get("sample"))
            except Diagnostic as exc:
                return dict(status="rejected", profile="catalogue_replace", name=replace_name,
                            issue=diagnostic_dict(exc))
            except Inconclusive as exc:
                return dict(status="inconclusive", profile="catalogue_replace", name=replace_name,
                            reason=str(exc))

        cat = self._load_catalogue(cat_arg, args.get("library")) if (cat_arg or self.default_catalogue) else None
        draft = bool(args.get("draft", False))
        include_vir = bool(args.get("include_vir", False))

        # Check if `source` is a unified One Core module (with domain declarations/multiple functions/lemmas/ADTs/etc.)
        if not against and not replace_name:
            try:
                ast_probe = parse(source, "rust", fragment="module", domain=True)
                has_domain_items = (
                    len(ast_probe.children) > 1
                    or any(c.tag in {"grant", "adt", "refine", "opaque_type", "cap", "provider", "arena", "lemma"}
                           for c in ast_probe.children)
                    or draft
                )
            except Diagnostic:
                has_domain_items = False
            if bool(args.get("fast", False)):
                from fast_check import FastEditSession
                if not hasattr(self, "_fast_session"):
                    self._fast_session = FastEditSession()
                try:
                    rep, _ = self._fast_session.check_source(source, prove=False, timeout_ms=timeout_ms)
                    return rep
                except Diagnostic as exc:
                    return dict(status="rejected", profile="fast_frontend", issue=diagnostic_dict(exc))
            if has_domain_items:
                try:
                    pure = self._load_pure(args.get("library"))
                    mod_cat = Catalogue.from_module(
                        source,
                        timeout_ms=timeout_ms,
                        pure=pure,
                        base_catalogue=cat,
                        draft=draft,
                    )
                    fn_summaries = {
                        fname: {
                            "status": mod_cat.records[fname].get("status", "verified"),
                            "plane": mod_cat.records[fname].get("plane", "host"),
                            "may_trap": mod_cat.records[fname].get("may_trap", False),
                            "guaranteed": mod_cat.records[fname].get("guaranteed", False),
                            "checks": mod_cat.records[fname].get("checks", 0),
                        }
                        for fname in mod_cat.functions
                    }
                    out = dict(
                        status="draft" if draft else "verified",
                        profile="unified_module",
                        snapshot=mod_cat.snapshot,
                        grants=[{"capability": g.capability, "scope": g.scope} for g in mod_cat.grants],
                        functions=fn_summaries,
                    )
                    if include_vir:
                        from vir import lower_function_to_vir
                        out["vir_perceus"] = {
                            fname: lower_function_to_vir(
                                fobj, mod_cat.types, verified=not draft,
                                plane=mod_cat.records[fname].get("plane", "host"),
                            ).perceus_stats
                            for fname, fobj in mod_cat.functions.items()
                        }
                    return out
                except Diagnostic as exc:
                    return dict(status="rejected", profile="unified_module", issue=diagnostic_dict(exc))
                except Inconclusive as exc:
                    return dict(status="inconclusive", profile="unified_module", reason=str(exc))

        if cat is not None:
            try:
                node = parse_domain_fn(source, body=True)
                if against:
                    decl_node = parse_domain_fn(against, body=False)
                    require(node, replace(node, children=node.children[:-1]) == decl_node,
                            f"{node.value} changed its approved declaration", "FIXED")
                headers = {
                    k: replace(fn, body=None)
                    for k, fn in cat.functions.items()
                    if cat.records[k].get("mixed_callable", True)
                }
                checker = Checker(cat.types, headers, ctx=cat.ctx)
                fn = checker.function(node)
                for dep in sorted(checker.calls):
                    if target := cat.records[dep].get("replacement"):
                        raise Diagnostic("DEPRECATED", fn.at, upgrade(fn.name, dep, target, cat.functions))
                used_headers = {k: headers[k] for k in checker.calls}
                validate(fn, cat.types, used_headers)
                all_h = {**headers, **cat.ctx.lemmas}
                proof = verify_domain_fn(
                    checker.proof_function,
                    cat.types,
                    {k: all_h[k] for k in checker.proof_calls},
                    timeout_ms,
                    implementations={**cat.functions, **cat.ctx.lemma_impls},
                )
                res_out = dict(profile="one_core", name=fn.name, **proof)
                if include_vir:
                    from vir import lower_function_to_vir
                    res_out["vir_perceus"] = lower_function_to_vir(fn, cat.types, verified=True).perceus_stats
                return res_out
            except Diagnostic as exc:
                # Fall through to pure verification only if source uses pure-only constructs outside domain syntax.
                if cat_arg is not None or exc.code not in {"UNSUPPORTED", "SYNTAX"}:
                    return dict(status="rejected", profile="one_core", issue=diagnostic_dict(exc))
            except Inconclusive as exc:
                return dict(status="inconclusive", profile="one_core", reason=str(exc))

        from impl_verify import verify as verify_pure
        from library import declaration
        from lower_program import lower as lower_program
        try:
            mod = parse(source)
            if against:
                approved = declaration(against)
            else:
                if len(mod.children) != 1 or mod.children[0].tag != "fn":
                    raise ValueError("supply 'against' when verifying multi-item modules")
                fn_node = mod.children[0]
                header = replace(fn_node, children=fn_node.children[:-1] if fn_node.children[-1].tag == "block" else fn_node.children)
                from lower_contract import lower as lower_contract
                approved = lower_contract(replace(mod, children=(header,)))
            pure = self._load_pure(args.get("library"))
            if pure is not None:
                return pure.prove(mod, approved, timeout_ms=timeout_ms)
            return verify_pure(lower_program(mod), approved, timeout_ms=timeout_ms)
        except Diagnostic as exc:
            # Fallback to standalone One Core / unified domain verification when annotations or domain types are present
            try:
                node = parse_domain_fn(source, body=True)
                if against:
                    decl_node = parse_domain_fn(against, body=False)
                    require(node, replace(node, children=node.children[:-1]) == decl_node,
                            f"{node.value} changed its approved declaration", "FIXED")
                mod_cat = Catalogue.from_module(
                    source,
                    timeout_ms=timeout_ms,
                    pure=self._load_pure(args.get("library")),
                    draft=draft,
                )
                rec = mod_cat.records[node.value]
                return dict(
                    status=rec.get("status", "verified"),
                    profile="one_core",
                    name=node.value,
                    plane=rec.get("plane", "host"),
                    guaranteed=rec.get("guaranteed", False),
                    checks=rec.get("checks", 0),
                )
            except Diagnostic as dom_exc:
                if "@" in source or "Field[" in source or "!" in source:
                    return dict(status="rejected", profile="one_core", issue=diagnostic_dict(dom_exc))
            except Inconclusive as inc_exc:
                return dict(status="inconclusive", profile="one_core", reason=str(inc_exc))
            return dict(status="rejected", profile="pure", issue=diagnostic_dict(exc))

    def _run(self, args: dict) -> dict:
        inputs = args["inputs"]
        if not isinstance(inputs, dict):
            raise ValueError("'inputs' must be a JSON object")
        wasm = bool(args.get("wasm", False))
        c99 = bool(args.get("c99", False))
        draft = bool(args.get("draft", False))
        name = args.get("name")
        source = args.get("source")
        if name and not source:
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            if cat is None:
                raise ValueError("running by 'name' without 'source' requires 'catalogue'")
            if c99:
                from c_emit import qualify_c_backend
                rep = qualify_c_backend("", [inputs], fn_name=name, catalogue=cat)
                return dict(engine="c99", name=name, result=cat.run(name, inputs), audit=rep["audit"],
                            vir_perceus=rep["vir_perceus"])
            if wasm:
                from one_wasm import Image
                image = Image(cat, name, grant=args.get("grant"))
                return dict(engine="one_wasm", name=name, result=image.run(inputs), wasm=image.report())
            return dict(engine="one_core", name=name, result=cat.run(name, inputs))

        if not source:
            raise ValueError("supply either 'name' (with 'catalogue') or 'source'")

        # Unified multi-item / draft / C99 / named-entry `.daj` module path
        try:
            ast_probe = parse(source, "rust", fragment="module", domain=True)
            use_unified = (
                c99
                or draft
                or bool(name)
                or len(ast_probe.children) > 1
                or any(c.tag in {"grant", "adt", "refine", "opaque_type", "cap", "provider", "arena", "lemma"}
                       for c in ast_probe.children)
            )
        except Diagnostic:
            use_unified = False

        if use_unified:
            base_cat = self._load_catalogue(args.get("catalogue"), args.get("library")) if (
                args.get("catalogue") or self.default_catalogue
            ) else None
            mod_cat = Catalogue.from_module(
                source,
                pure=self._load_pure(args.get("library")),
                base_catalogue=base_cat,
                draft=draft,
            )
            target = name or list(mod_cat.functions)[-1]
            if c99:
                from c_emit import qualify_c_backend
                rep = qualify_c_backend("", [inputs], fn_name=target, catalogue=mod_cat)
                return dict(engine="c99", name=target, result=mod_cat.run(target, inputs),
                            audit=rep["audit"], vir_perceus=rep["vir_perceus"])
            if wasm:
                from one_wasm import Image
                image = Image(mod_cat, target, grant=args.get("grant"))
                return dict(engine="one_wasm", name=target, result=image.run(inputs), wasm=image.report())
            return dict(engine="one_core", name=target, result=mod_cat.run(target, inputs))
        if wasm:
            cat = self._load_catalogue(args.get("catalogue"), args.get("library"))
            if cat is not None:
                # Build an ephemeral single-entry image on top of the catalogue types & functions.
                from one_wasm import Image
                node = parse_domain_fn(source, body=True)
                headers = {k: replace(f, body=None) for k, f in cat.functions.items()
                           if cat.records[k].get("mixed_callable", True)}
                checker = Checker(cat.types, headers)
                fn = checker.function(node)
                validate(fn, cat.types, {k: headers[k] for k in checker.calls})
                verify_domain_fn(fn, cat.types, {k: headers[k] for k in checker.calls}, 5000,
                                 implementations=cat.functions)
                shim = type("_Shim", (), {
                    "types": cat.types,
                    "functions": {**cat.functions, fn.name: fn},
                    "records": {**cat.records, fn.name: {"replacement": None}},
                    "snapshot": cat.snapshot,
                })()
                image = Image(shim, fn.name, grant=args.get("grant"))
                return dict(engine="one_wasm", name=fn.name, result=image.run(inputs))
            from lower_contract import lower as lower_contract
            from wasm_build import build_module
            mod = parse(source)
            fn_node = mod.children[-1]
            header = replace(fn_node, children=fn_node.children[:-1])
            spec = lower_contract(replace(mod, children=(header,)))
            img = build_module(mod, spec, library=self._load_pure(args.get("library")))
            return dict(engine="wasm", name=spec.name, result=img.run(inputs), wasm=img.report())

        from core_import import execute
        from lower_program import lower as lower_program
        mod = parse(source)
        return dict(engine="one_core", result=execute(lower_program(mod), inputs))

    def handle(self, message: dict) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or "method" not in message:
            return {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                    "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"}}
        method = message["method"]
        req_id = message.get("id")
        is_notification = "id" not in message
        params = message.get("params") or {}

        if is_notification:
            return None

        try:
            if method == "initialize":
                requested = params.get("protocolVersion") if isinstance(params, dict) else None
                version = requested if isinstance(requested, str) and requested else DEFAULT_PROTOCOL
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": version,
                        "capabilities": {"tools": {}},
                        "serverInfo": SERVER_INFO,
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
            if method == "tools/call":
                tool_name = params.get("name")
                tool_args = params.get("arguments") or {}
                try:
                    payload = self.call_tool(tool_name, tool_args)
                    text = payload["formatted"] if tool_name == "daj_format" else json.dumps(payload, indent=2)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "structuredContent": payload,
                            "isError": False,
                        },
                    }
                except Diagnostic as exc:
                    err_payload = dict(error="diagnostic", issue=diagnostic_dict(exc))
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(err_payload, indent=2)}],
                            "structuredContent": err_payload,
                            "isError": True,
                        },
                    }
                except (KeyError, ValueError, TypeError) as exc:
                    err_payload = dict(error=type(exc).__name__, message=str(exc))
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(err_payload, indent=2)}],
                            "structuredContent": err_payload,
                            "isError": True,
                        },
                    }
            if any(t["name"] == method for t in TOOLS):
                return {"jsonrpc": "2.0", "id": req_id, "result": self.call_tool(method, params)}
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"}}
        except Diagnostic as exc:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32001, "message": str(exc), "data": diagnostic_dict(exc)}}
        except (KeyError, ValueError, TypeError) as exc:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32602, "message": str(exc)}}


def _read_message(stream) -> tuple[dict | None, str]:
    while True:
        line = stream.readline()
        if not line:
            return None, "line"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            return json.loads(body.decode("utf-8")), "framed"
        return json.loads(stripped.decode("utf-8")), "line"


def _write_message(stream, payload: dict, mode: str):
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if mode == "framed":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(server: ToolServer, stdin=None, stdout=None) -> int:
    inp = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout.buffer
    while True:
        try:
            msg, mode = _read_message(inp)
        except json.JSONDecodeError as exc:
            _write_message(out, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": f"Parse error: {exc}"}}, "line")
            continue
        if msg is None:
            return 0
        reply = server.handle(msg)
        if reply is not None:
            _write_message(out, reply, mode)


def command(args) -> int:
    srv = ToolServer(default_catalogue=args.catalogue, default_library=args.library)
    return serve_stdio(srv)

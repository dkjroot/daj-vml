"""Canonical Core-stored 7-kind training pipeline, AST-shingle leakage detector & 24GB QLoRA bundle exporter.

Implements Milestone 48 (`vision/training.md` §§3–7):
  1. Emits all 7 dataset task kinds from verified Core catalogues + Layer-1 stdlib:
       - `seed_program`
       - `task_to_spec`
       - `spec_to_impl`
       - `mutation_repair`
       - `spec_change_patch`
       - `spec_to_explain`
       - `tool_use_transcript` (multi-turn MCP `daj_index`/`daj_verify` repair loop)
  2. Screens every training candidate against held-out Stage 0 tasks using BOTH:
       - Exact alpha-normalized `executable_id` matching, AND
       - Structural Core AST `k`-shingle Jaccard similarity (`>= 0.80` near-duplicate gate)
  3. Exports a local single-24GB-GPU Unsloth/TRL QLoRA + llama.cpp GBNF bundle (`daj train-kit`).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sys
from typing import Any

from corpus import (
    EXAMPLES,
    HERE,
    _mutate_body_candidates,
    held_out_stage0_hashes,
    lexicon_coverage,
    load_lexicon_words,
    reject_gaming_candidate,
)
from discovery import digest, executable_id, revision
from domain_core import Checker
from domain_library import Catalogue
from explain import explain_source, load_pure_library, render_english
from fmt import format_source
from grammar import DAJ_GBNF, validate_gbnf
from interface_view import build_interface_view
from lower_program import lower as lower_program
from parser import parse
from stdlib_lib import STDLIB_MANIFEST
from tool_server import ToolServer
from tree import Diagnostic


PIPELINE_VERSION = "daj-train-v2"
ALL_SEVEN_KINDS = (
    "seed_program",
    "task_to_spec",
    "spec_to_impl",
    "mutation_repair",
    "spec_change_patch",
    "spec_to_explain",
    "tool_use_transcript",
)


def _normalize_kind(kind: str) -> str:
    if kind.startswith("["):
        return "[]" + kind.partition("]")[2]
    return kind


def ast_shingles_from_tree(mod, *, k: int = 3) -> frozenset[str]:
    """Extract alpha-insensitive structural AST `k`-shingles from a parsed module `Node`."""
    tokens: list[str] = []

    def visit_node(node, bound: dict[str, str]):
        tag = node.tag
        val = node.value
        if tag in {"fn", "kernel"}:
            local = {}
            tokens.append(f"decl:{tag}")
            for ch in node.children:
                if ch.tag == "param":
                    local[ch.value] = f"p{len(local)}"
                    tokens.append("param")
                else:
                    visit_node(ch, local)
            return
        if tag in {"let", "mut"}:
            bound[val] = f"v{len(bound)}"
            tokens.append(f"bind:{tag}")
            for ch in node.children:
                visit_node(ch, bound)
            return
        if tag == "name":
            norm = bound.get(val, "id")
            tokens.append(f"name:{norm}")
            return
        if tag == "number":
            n = int(val)
            bucket = "0" if n == 0 else ("1" if n == 1 else ("small" if n <= 16 else "const"))
            tokens.append(f"num:{bucket}")
            return
        label = f"{tag}:{val}" if tag in {"binary", "unary", "type_ref"} else tag
        tokens.append(label)
        for ch in node.children:
            visit_node(ch, bound)

    for item in mod.children:
        visit_node(item, {})

    if len(tokens) < k:
        return frozenset({"|".join(tokens)}) if tokens else frozenset()
    return frozenset("|".join(tokens[i:i + k]) for i in range(len(tokens) - k + 1))


def ast_shingles(source: str, *, k: int = 3) -> frozenset[str]:
    """Extract alpha-insensitive structural Core/AST `k`-shingles for near-duplicate leakage screening."""
    return ast_shingles_from_tree(parse(source, domain=True), k=k)


def jaccard_similarity(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


@dataclass(frozen=True)
class HeldOutBenchmarkIndex:
    exact_ids: frozenset[str]
    shingle_sets: tuple[tuple[str, frozenset[str]], ...]


def load_stage0_benchmark_index(*, k: int = 3) -> HeldOutBenchmarkIndex:
    stage0_dir = HERE.parent / "stage0"
    sys_added = False
    if str(stage0_dir) not in sys.path:
        sys.path.insert(0, str(stage0_dir))
        sys_added = True
    try:
        from materials import Kit
        from replay import assemble
        kit = Kit()
        exact: set[str] = set()
        shingles: list[tuple[str, frozenset[str]]] = []
        for name, task in sorted(kit.tasks.items()):
            if task["kind"] in {"audit", "explain"}:
                continue
            try:
                ref_src = kit.reference(name, "rust")
                tree = assemble(task, ref_src, "rust")
            except Exception:
                continue
            try:
                prog = lower_program(tree)
                exact.add(executable_id(prog))
            except Exception:
                pass
            try:
                shingles.append((name, ast_shingles_from_tree(tree, k=k)))
            except Exception:
                continue
        return HeldOutBenchmarkIndex(frozenset(exact), tuple(shingles))
    finally:
        if sys_added and str(stage0_dir) in sys.path:
            sys.path.remove(str(stage0_dir))


def screen_candidate_leakage(source: str, bench: HeldOutBenchmarkIndex, *,
                             near_dup_threshold: float = 0.80) -> dict[str, Any]:
    """Screen `source` against held-out Stage 0 tasks by exact Core ID and AST-shingle Jaccard similarity."""
    try:
        pure_prog = lower_program(parse(source))
        if executable_id(pure_prog) in bench.exact_ids:
            return {"leaked": True, "reason": "exact_core_id", "max_similarity": 1.0, "matched_task": "stage0_exact"}
    except Diagnostic:
        pass

    cand_shingles = ast_shingles(source, k=3)
    best_sim = 0.0
    best_task = ""
    for task_name, ref_shingles in bench.shingle_sets:
        sim = jaccard_similarity(cand_shingles, ref_shingles)
        if sim > best_sim:
            best_sim = sim
            best_task = task_name
    if best_sim >= near_dup_threshold:
        return {
            "leaked": True,
            "reason": "near_duplicate_ast_shingles",
            "max_similarity": round(best_sim, 4),
            "matched_task": best_task,
        }
    return {
        "leaked": False,
        "reason": "clean",
        "max_similarity": round(best_sim, 4),
        "matched_task": best_task,
    }


def _synthesize_spec_change_pair(name: str, canon_spec: str, canon_impl: str) -> dict | None:
    """Create a verified `(old_spec, old_impl) -> (new_spec, new_impl)` contract-evolution task where applicable."""
    # Look for safe bound/constant evolutions on verified scalar/stdlib functions
    evolutions = [
        ("<= 100", "<= 200"),
        ("pos + 2", "pos + 2"),  # skip no-op
        ("+ 50) / 100", "+ 0) / 100"),
    ]
    if "clamp_u32" == name:
        new_spec = (
            "@guaranteed\n"
            "fn clamp_u32(x: u32, lo: u32, hi: u32) -> r: u32\n"
            "  pre lo <= hi and hi <= 10000\n"
            "  post lo <= r <= hi\n"
            "  post x < lo => r == lo\n"
            "  post x > hi => r == hi\n"
            "  post lo <= x <= hi => r == x\n"
        )
        new_impl = new_spec + "{\n" + canon_impl.split("{\n", 1)[1]
        return {"old_spec": canon_spec, "old_impl": canon_impl, "new_spec": format_source(new_spec),
                "new_impl": format_source(new_impl), "change_summary": "Tighten precondition upper cap hi <= 10000."}
    for old_frag, new_frag in evolutions:
        if old_frag == new_frag:
            continue
        if old_frag in canon_spec and old_frag in canon_impl:
            ns = canon_spec.replace(old_frag, new_frag)
            ni = canon_impl.replace(old_frag, new_frag)
            try:
                ns_f = format_source(ns)
                ni_f = format_source(ni)
                fn = Checker({}, {}).function(parse(ni_f, domain=True).children[0])
                import domain_proof
                rep = domain_proof.verify(fn, {}, {}, 3000, implementations={})
                if rep["status"] == "verified":
                    return {
                        "old_spec": canon_spec,
                        "old_impl": canon_impl,
                        "new_spec": ns_f,
                        "new_impl": ni_f,
                        "change_summary": f"Update specification rule `{old_frag}` -> `{new_frag}`.",
                    }
            except Exception:
                continue
    return None


def build_seven_kind_dataset(*, near_dup_threshold: float = 0.80,
                             manifests: list[Path] | None = None) -> dict[str, Any]:
    """Generate the Core-stored, leakage-screened 7-kind training dataset (`training.md` §§3–7)."""
    lex_words = load_lexicon_words()
    bench = load_stage0_benchmark_index(k=3)
    pure_lib = load_pure_library(EXAMPLES / "library.toml")

    if manifests is None:
        manifests = [
            STDLIB_MANIFEST,
            HERE / "unified_examples" / "patch_doc.daj",
            HERE / "trading" / "trading.toml",
            HERE / "bootstrap" / "bootstrap.toml",
            HERE / "tcb_kernel" / "farkas_kernel.daj",
            EXAMPLES / "quotation" / "quotation.toml",
            EXAMPLES / "orders" / "orders.toml",
            EXAMPLES / "documents" / "documents.toml",
            EXAMPLES / "transactions" / "transactions.toml",
            EXAMPLES / "desk" / "book.toml",
            EXAMPLES / "desk" / "stock.toml",
            EXAMPLES / "desk" / "ui.toml",
            EXAMPLES / "desk" / "dispatch.toml",
        ]

    no_pure_manifests = {
        STDLIB_MANIFEST.resolve(),
        (HERE / "unified_examples" / "patch_doc.daj").resolve(),
        (HERE / "trading" / "trading.toml").resolve(),
        (HERE / "bootstrap" / "bootstrap.toml").resolve(),
        (HERE / "tcb_kernel" / "farkas_kernel.daj").resolve(),
    }

    seen_core_hashes: set[str] = set()
    quarantined: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    for manifest_path in manifests:
        skip_pure = manifest_path.resolve() in no_pure_manifests or manifest_path.suffix == ".daj"
        use_pure = None if skip_pure else pure_lib
        cat = Catalogue.load(manifest_path, pure=use_pure, timeout_ms=10000)
        srv = ToolServer(
            default_catalogue=manifest_path,
            default_library=None if skip_pure else (EXAMPLES / "library.toml"),
        )
        iface_bundle = build_interface_view(catalogue=cat)
        iface_context = iface_bundle["interface"]

        for name, raw_entry in sorted(cat.raw.items()):
            raw_spec, raw_impl = (
                (raw_entry.spec, raw_entry.body)
                if hasattr(raw_entry, "spec")
                else (raw_entry[0], raw_entry[1])
            )
            fn = cat.functions[name]
            core_hash = revision(fn)
            if core_hash in seen_core_hashes:
                continue

            canon_spec = format_source(raw_spec)
            canon_impl = format_source(raw_impl)
            leak = screen_candidate_leakage(canon_impl, bench, near_dup_threshold=near_dup_threshold)
            if leak["leaked"]:
                quarantined.append({"name": name, "manifest": manifest_path.name, **leak})
                continue

            ok_gate, _ = reject_gaming_candidate(canon_spec, canon_impl)
            if not ok_gate:
                continue

            seen_core_hashes.add(core_hash)
            explanation = render_english(explain_source(canon_spec, catalogue=cat))
            lex_cov = lexicon_coverage(canon_impl, lex_words)

            provenance = {
                "origin": "hand_written_verified_seed",
                "toolchain": PIPELINE_VERSION,
                "licence": "MIT-or-Apache-2.0-project-seed",
            }

            # 1. seed_program
            records.append({
                "format": "daj.train.v2",
                "kind": "seed_program",
                "name": name,
                "core_hash": core_hash,
                "manifest": manifest_path.name,
                "lexicon_coverage": lex_cov,
                "source": canon_impl,
                **provenance,
            })

            # 2. task_to_spec
            records.append({
                "format": "daj.train.v2",
                "kind": "task_to_spec",
                "name": name,
                "core_hash": core_hash,
                "manifest": manifest_path.name,
                "prompt": f"Write the canonical DAJ contract declaration for `{name}` matching this plain-English requirement:\n{explanation}",
                "target": canon_spec,
                **provenance,
            })

            # 3. spec_to_impl (with body-free interface context)
            records.append({
                "format": "daj.train.v2",
                "kind": "spec_to_impl",
                "name": name,
                "core_hash": core_hash,
                "manifest": manifest_path.name,
                "interface_context": iface_context,
                "spec": canon_spec,
                "target": canon_impl,
                **provenance,
            })

            # 4. spec_to_explain
            records.append({
                "format": "daj.train.v2",
                "kind": "spec_to_explain",
                "name": name,
                "core_hash": core_hash,
                "manifest": manifest_path.name,
                "spec": canon_spec,
                "target": explanation,
                **provenance,
            })

            # 5. spec_change_patch (when available)
            evo = _synthesize_spec_change_pair(name, canon_spec, canon_impl)
            if evo is not None:
                records.append({
                    "format": "daj.train.v2",
                    "kind": "spec_change_patch",
                    "name": name,
                    "core_hash": core_hash,
                    "manifest": manifest_path.name,
                    **provenance,
                    **evo,
                })

            # 6 & 7. mutation_repair + multi-turn MCP tool_use_transcript
            for mut_kind, mutated_src in _mutate_body_candidates(canon_impl):
                try:
                    mut_canon = format_source(mutated_src)
                except Diagnostic:
                    continue
                verdict = srv.call_tool("daj_verify", {"replace": name, "source": mut_canon, "timeout_ms": 10000})
                if verdict.get("status") == "rejected" and "issue" in verdict:
                    mut_prov = {
                        "origin": f"compiler_verified_mutation:{name}:{mut_kind}",
                        "toolchain": PIPELINE_VERSION,
                        "licence": "MIT-or-Apache-2.0-project-seed",
                    }
                    records.append({
                        "format": "daj.train.v2",
                        "kind": "mutation_repair",
                        "name": name,
                        "core_hash": core_hash,
                        "mutation": mut_kind,
                        "spec": canon_spec,
                        "broken_source": mut_canon,
                        "diagnostic": verdict["issue"],
                        "target": canon_impl,
                        **mut_prov,
                    })

                    fixed_verdict = srv.call_tool("daj_verify", {"replace": name, "source": canon_impl, "timeout_ms": 10000})
                    if fixed_verdict.get("status") == "verified":
                        records.append({
                            "format": "daj.train.v2",
                            "kind": "tool_use_transcript",
                            "name": name,
                            "core_hash": core_hash,
                            **mut_prov,
                            "turns": [
                                {"role": "user", "content": f"Implement and verify `{name}` against its approved contract."},
                                {"role": "assistant_tool_call", "tool": "daj_view", "arguments": {}},
                                {"role": "tool_result", "tool": "daj_view", "token_ratio": iface_bundle["token_ratio"]},
                                {"role": "assistant_tool_call", "tool": "daj_verify",
                                 "arguments": {"replace": name, "source": mut_canon}},
                                {"role": "tool_result", "tool": "daj_verify",
                                 "output": {"status": "rejected", "issue": verdict["issue"]}},
                                {"role": "assistant_tool_call", "tool": "daj_verify",
                                 "arguments": {"replace": name, "source": canon_impl}},
                                {"role": "tool_result", "tool": "daj_verify",
                                 "output": {"status": "verified", "checks": fixed_verdict.get("checks", 0)}},
                                {"role": "assistant", "content": canon_impl},
                            ],
                        })
                    break

    counts = {k: 0 for k in ALL_SEVEN_KINDS}
    for r in records:
        counts[r["kind"]] = counts.get(r["kind"], 0) + 1

    return {
        "version": PIPELINE_VERSION,
        "unique_core_functions": len(seen_core_hashes),
        "stage0_exact_held_out": len(bench.exact_ids),
        "stage0_shingle_tasks": len(bench.shingle_sets),
        "quarantined": quarantined,
        "counts": counts,
        "records": records,
    }


def qlora_24gb_config() -> dict[str, Any]:
    """Local single-24GB-GPU Unsloth / HuggingFace TRL QLoRA configuration (`training.md` §6)."""
    return {
        "profile": "daj-local-24gb-qlora-v1",
        "offline_only": True,
        "recommended_base_models": [
            "Qwen2.5-Coder-7B-Instruct",
            "Qwen2.5-Coder-14B-Instruct",
        ],
        "quantization": {
            "load_in_4bit": True,
            "bnb_4bit_quant_type": "nf4",
            "bnb_4bit_compute_dtype": "bfloat16",
            "bnb_4bit_use_double_quant": True,
        },
        "lora": {
            "r": 32,
            "lora_alpha": 64,
            "lora_dropout": 0.0,
            "target_modules": ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        },
        "training": {
            "max_seq_length": 4096,
            "per_device_train_batch_size": 2,
            "gradient_accumulation_steps": 8,
            "learning_rate": 2e-4,
            "lr_scheduler_type": "cosine",
            "warmup_ratio": 0.05,
            "num_train_epochs": 3,
            "gradient_checkpointing": True,
            "seed": 2026,
        },
        "inference_decoding": {
            "grammar_file": "daj_v0.gbnf",
            "verifier_loop": "daj serve (stdio MCP)",
            "max_repair_iterations": 4,
        },
    }


def record_to_sft_messages(rec: dict[str, Any]) -> dict[str, Any]:
    """Render any 7-kind Core training record into a ChatML `messages` training example (`training.md` §§3–5)."""
    sys_msg = (
        "You are a verified Rust-style DAJ compiler assistant. "
        "Preserve approved contracts exactly, never weaken validation rules or add unproved runtime checks, "
        "and emit canonical DAJ source."
    )
    kind = rec["kind"]
    if kind == "seed_program":
        user = f"Write the canonical verified DAJ implementation for `{rec['name']}`."
        assistant = rec["source"]
    elif kind == "task_to_spec":
        user = rec["prompt"]
        assistant = rec["target"]
    elif kind == "spec_to_impl":
        user = (
            f"Interface context:\n{rec['interface_context']}\n"
            f"Implement the following approved DAJ specification without altering its header or clauses:\n{rec['spec']}"
        )
        assistant = rec["target"]
    elif kind == "spec_to_explain":
        user = f"Explain this DAJ specification in plain English for a designer review:\n{rec['spec']}"
        assistant = rec["target"]
    elif kind == "spec_change_patch":
        user = (
            f"Change request: {rec['change_summary']}\n"
            f"Previous verified implementation:\n{rec['old_impl']}\n"
            f"Updated approved specification:\n{rec['new_spec']}\n"
            f"Return the updated verified DAJ implementation."
        )
        assistant = rec["new_impl"]
    elif kind == "mutation_repair":
        user = (
            f"Repair this broken DAJ implementation so it verifies against its approved contract.\n"
            f"Candidate:\n{rec['broken_source']}\n"
            f"Compiler diagnostic:\n{json.dumps(rec['diagnostic'], sort_keys=True)}"
        )
        assistant = rec["target"]
    elif kind == "tool_use_transcript":
        msgs = [{"role": "system", "content": sys_msg}]
        for turn in rec["turns"]:
            role = turn["role"]
            if role == "user":
                msgs.append({"role": "user", "content": turn["content"]})
            elif role == "assistant_tool_call":
                msgs.append({
                    "role": "assistant",
                    "content": json.dumps({"tool": turn["tool"], "arguments": turn["arguments"]}, sort_keys=True),
                })
            elif role == "tool_result":
                payload = {k: v for k, v in turn.items() if k != "role"}
                msgs.append({"role": "user", "content": f"TOOL_RESULT: {json.dumps(payload, sort_keys=True)}"})
            elif role == "assistant":
                msgs.append({"role": "assistant", "content": turn["content"]})
        return {
            "kind": kind,
            "name": rec["name"],
            "core_hash": rec["core_hash"],
            "messages": msgs,
        }
    else:
        raise ValueError(f"unsupported training record kind {kind!r}")

    return {
        "kind": kind,
        "name": rec["name"],
        "core_hash": rec["core_hash"],
        "messages": [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": user},
            {"role": "assistant", "content": assistant},
        ],
    }


def export_train_kit(out_dir: Path, *, near_dup_threshold: float = 0.80,
                     manifests: list[Path] | None = None) -> dict[str, Any]:
    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    gbnf_check = validate_gbnf(DAJ_GBNF)
    dataset = build_seven_kind_dataset(near_dup_threshold=near_dup_threshold, manifests=manifests)

    # Deterministic 90/10 hash-stratified train/val split by `core_hash` so no function leaks across train & val!
    train_rows = []
    val_rows = []
    for rec in dataset["records"]:
        bucket = int(rec["core_hash"][:8], 16) % 10
        (val_rows if bucket == 0 else train_rows).append(rec)

    sft_train = [record_to_sft_messages(r) for r in train_rows]
    sft_val = [record_to_sft_messages(r) for r in val_rows]

    (out_dir / "train.jsonl").write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in train_rows) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (out_dir / "val.jsonl").write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in val_rows) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (out_dir / "sft_messages_train.jsonl").write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in sft_train) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (out_dir / "sft_messages_val.jsonl").write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in sft_val) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (out_dir / "daj_v0.gbnf").write_text(DAJ_GBNF, encoding="utf-8", newline="\n")
    (out_dir / "qlora_24gb_config.json").write_text(
        json.dumps(qlora_24gb_config(), indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    audit = {
        "version": dataset["version"],
        "unique_core_functions": dataset["unique_core_functions"],
        "counts_by_kind": dataset["counts"],
        "train_records": len(train_rows),
        "val_records": len(val_rows),
        "stage0_exact_held_out": dataset["stage0_exact_held_out"],
        "stage0_shingle_tasks": dataset["stage0_shingle_tasks"],
        "quarantined_benchmark_matches": dataset["quarantined"],
        "gbnf": gbnf_check,
    }
    (out_dir / "leakage_audit.json").write_text(
        json.dumps(audit, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return audit


def command(args) -> int:
    if args.out:
        audit = export_train_kit(args.out)
        print(json.dumps(audit, indent=2))
        return 0
    dataset = build_seven_kind_dataset()
    summary = {k: v for k, v in dataset.items() if k != "records"}
    summary["total_records"] = len(dataset["records"])
    print(json.dumps(summary, indent=2))
    return 0

"""Verification & regression suite for Milestone 55:
Expanded Unified 7-Kind Corpus, Offline MCP Model Evaluation Harness,
Paired Editing/Context Trials, and Local 24GB QLoRA SFT + Expert Iteration Loop.
"""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from corpus import reject_gaming_candidate
from eval_harness import (
    LocalLoopbackChatClient,
    ScriptedEvalClient,
    compare_adapter_runs,
    detect_unsupported_rust_habits,
    run_general_ability_sanity,
    run_paired_context_trial,
    run_paired_edit_trial,
    run_sorting_repair_benchmark,
    run_unified_benchmark,
)
from qlora_runner import (
    expert_iteration_filter,
    preflight_24gb_qlora,
    prepare_qlora_workspace,
)
import sort_lab
from training_pipeline import ALL_SEVEN_KINDS, build_seven_kind_dataset


class ExpandedCorpusAndQloraPipelineTests(unittest.TestCase):

    def test_loopback_enforced_and_anti_gaming_catches_injected_runtime_check(self):
        # 1. Remote host MUST be blocked by construction (`training.md` §8)
        with self.assertRaises(ValueError):
            LocalLoopbackChatClient(host="api.openai.com", port=443)
        ok_local = LocalLoopbackChatClient(host="127.0.0.1", port=8011)
        self.assertEqual(ok_local.host, "127.0.0.1")

        # 2. Unsupported Rust habit detector flags macros, unwrap, &mut, Vec, and wildcard `_ =>`
        habits = detect_unsupported_rust_habits(
            'fn f(x: &mut Vec<u32>) { println!("hi"); x.unwrap(); match y { _ => 0 } // comment }'
        )
        for expected in ("rust_macro", "unwrap_or_expect", "mut_ref_syntax", "heap_vec_or_string",
                         "wildcard_match_arm", "double_slash_comment"):
            self.assertIn(expected, habits)

        # 3. `reject_gaming_candidate` blocks runtime `check(...)` injected into `@guaranteed` / infallible spec!
        spec = (
            "@shared\n"
            "@guaranteed\n"
            "fn bounded_inc(x: u32) -> r: u32\n"
            "  pre x < 100\n"
            "  post r == x + 1\n"
        )
        cheated = spec + "{\n  check(x < 100);\n  x + 1\n}\n"
        accepted, reason = reject_gaming_candidate(spec, cheated)
        self.assertFalse(accepted)
        self.assertIn("check(...)", reason)

    def test_expanded_corpus_includes_unified_modules_trading_and_sft_conversations(self):
        ds = build_seven_kind_dataset()
        # With stdlib + patch_doc + trading + bootstrap + 8 domain catalogues, unique Core functions >= 55!
        self.assertGreaterEqual(ds["unique_core_functions"], 55)
        for kind in ALL_SEVEN_KINDS:
            self.assertGreater(ds["counts"][kind], 0, f"missing 7-kind task {kind}")

        manifests_present = {r.get("manifest") for r in ds["records"] if "manifest" in r}
        self.assertIn("patch_doc.daj", manifests_present)
        self.assertIn("trading.toml", manifests_present)
        self.assertIn("bootstrap.toml", manifests_present)

        with TemporaryDirectory() as tmp:
            ws_dir = Path(tmp) / "qlora_ws"
            here = Path(__file__).resolve().parent
            ws = prepare_qlora_workspace(
                ws_dir,
                manifests=[
                    here / "unified_examples" / "patch_doc.daj",
                    here / "trading" / "trading.toml",
                ],
            )
            for fname in (
                "train.jsonl",
                "val.jsonl",
                "sft_messages_train.jsonl",
                "sft_messages_val.jsonl",
                "daj_v0.gbnf",
                "qlora_24gb_config.json",
                "leakage_audit.json",
                "train_qlora_24gb.py",
                "run_qlora_local.sh",
                "preflight.json",
            ):
                self.assertIn(fname, ws["files"])
            first_sft = json.loads((ws_dir / "sft_messages_train.jsonl").read_text(encoding="utf-8").splitlines()[0])
            self.assertGreaterEqual(len(first_sft["messages"]), 3)

        pre = preflight_24gb_qlora()
        self.assertTrue(pre["offline_enforced"])

    def test_verifier_gated_expert_iteration_filter(self):
        spec = (
            "@shared\n"
            "@guaranteed\n"
            "fn triple_capped(x: u32) -> r: u32\n"
            "  pre x <= 1000\n"
            "  post r <= 1500 and r == min(1500, x * 3)\n"
        )
        valid_cand = spec + "{\n  min(1500, x * 3)\n}\n"
        wrong_cand = spec + "{\n  x * 2\n}\n"
        weakened_cand = (
            "@shared\n"
            "@guaranteed\n"
            "fn triple_capped(x: u32) -> r: u32\n"
            "  pre x <= 10\n"
            "  post r <= 1500\n"
            "{\n  x * 3\n}\n"
        )
        check_injected = spec + "{\n  check(x <= 500);\n  min(1500, x * 3)\n}\n"

        rep = expert_iteration_filter([
            {"name": "triple_capped", "spec": spec, "candidate": valid_cand},
            {"name": "triple_capped", "spec": spec, "candidate": valid_cand},  # duplicate Core hash!
            {"name": "triple_capped", "spec": spec, "candidate": wrong_cand},
            {"name": "triple_capped", "spec": spec, "candidate": weakened_cand},
            {"name": "triple_capped", "spec": spec, "candidate": check_injected},
        ])
        self.assertEqual(rep["accepted_count"], 1)
        self.assertEqual(rep["rejected_count"], 4)
        reasons = {r["reason"].split(":")[0] for r in rep["rejected"]}
        self.assertEqual(reasons, {"duplicate_core_hash", "verification_failed", "gaming"})

    def test_mcp_eval_harness_unified_paired_edit_context_sorting_and_adapter_matrix(self):
        solutions = {
            "capped_maker_fee": (
                "refine BasisPts = u32 valid it <= 500\n"
                "@shared\n"
                "@guaranteed\n"
                "fn capped_maker_fee(notional: u32, rate: BasisPts, cap: u32) -> r: u32\n"
                "  pre notional <= 1000000\n"
                "  post r <= cap and r == min(cap, notional * u32(rate) / 10000)\n"
                "{\n"
                "  min(cap, notional * u32(rate) / 10000)\n"
                "}\n"
            ),
            "patch_stop_policy": (
                "type StopPolicy = disabled | trailing(gap_cents: u32) | fixed_stop(stop_cents: u32) valid true\n"
                "@shared\n"
                "fn patch_stop_policy(cur: StopPolicy, patch: Field[u32]) -> r: StopPolicy\n"
                "  post patch is empty => r is disabled\n"
                "  post patch is set(px) => not (r is disabled)\n"
                "  post patch is set(px) => (r is trailing(g) => false)\n"
                "  post patch is set(px) => (r is fixed_stop(s) => s == px)\n"
                "  post patch is unset => (cur is disabled => r is disabled)\n"
                "{\n"
                "  match patch {\n"
                "    unset => cur,\n"
                "    empty => StopPolicy::disabled,\n"
                "    set(px) => StopPolicy::fixed_stop(px),\n"
                "  }\n"
                "}\n"
            ),
            "check_quote_band": (
                "refine QuoteCents = u32 valid 1 <= it <= 5000000\n"
                "type MarginErr = below_floor | above_cap\n"
                "@notrap\n"
                "fn check_quote_band(px: QuoteCents, floor_px: QuoteCents, cap_px: QuoteCents) -> r: QuoteCents ! MarginErr\n"
                "  pre u32(floor_px) <= u32(cap_px)\n"
                "  post r is err(below_floor) == (u32(px) < u32(floor_px))\n"
                "  post r is err(above_cap) == (u32(px) > u32(cap_px))\n"
                "  post r is ok(v) => u32(v) == u32(px)\n"
                "{\n"
                "  if u32(px) < u32(floor_px) {\n"
                "    err(below_floor)\n"
                "  } else {\n"
                "    if u32(px) > u32(cap_px) {\n"
                "      err(above_cap)\n"
                "    } else {\n"
                "      ok(px)\n"
                "    }\n"
                "  }\n"
                "}\n"
            ),
            "count_within_limit": (
                "fn count_within_limit[n](xs: [n]u32, limit: u32) -> r: u32\n"
                "  post r <= n\n"
                "{\n"
                "  let mut i: u32 = 0;\n"
                "  let mut hits: u32 = 0;\n"
                "  while i < n\n"
                "    inv 0 <= i <= n\n"
                "    inv hits <= i\n"
                "    measure n - i\n"
                "  {\n"
                "    if xs[i] <= limit {\n"
                "      hits = hits + 1;\n"
                "    }\n"
                "    i = i + 1;\n"
                "  }\n"
                "  hits\n"
                "}\n"
            ),
        }

        # Simulated base model: fails round 1 on `capped_maker_fee` with a Rust habit + weakened contract attempt,
        # then repairs in round 2! Simulated adapter: solves all 4 on round 1 with no card in prompt!
        def base_responder(messages: list[dict[str, str]], call_no: int) -> str:
            user = messages[-1]["content"]
            if "capped_maker_fee" in user and "Previous candidate:" not in user:
                return (
                    "refine BasisPts = u32 valid it <= 500\n"
                    "@shared\n"
                    "@guaranteed\n"
                    "fn capped_maker_fee(notional: u32, rate: BasisPts, cap: u32) -> r: u32\n"
                    "  pre notional <= 100\n"
                    "  post r <= cap\n"
                    "{\n  # weakened!\n  0\n}\n"
                )
            for k, ans in solutions.items():
                if k in user:
                    return ans
            return ""

        def adapter_responder(messages: list[dict[str, str]], call_no: int) -> str:
            user = messages[-1]["content"]
            if "daj_edit" in user:
                if "cap_bps" in user:
                    return json.dumps({"op": "replace_expr", "function": "cap_bps", "target": "100", "with": "250"})
                return json.dumps({"op": "replace_expr", "function": "fee_from_bps", "target": "1000", "with": "10000"})
            if "cap_bps" in user:
                return (
                    "@shared\n@guaranteed\nfn cap_bps(x: u32) -> r: u32\n"
                    "  post r <= 250\n  post x <= 250 => r == x\n  post x > 250 => r == 250\n"
                    "{\n  min(x, 250)\n}\n"
                )
            if "fee_from_bps" in user:
                return (
                    "@shared\n@guaranteed\nfn fee_from_bps(amount: u32, bps: u32) -> r: u32\n"
                    "  pre amount <= 100000 and bps <= 1000\n  post r == amount * bps / 10000\n"
                    "{\n  amount * bps / 10000\n}\n"
                )
            if "is_order_blocked" in user:
                return (
                    "@shared\nfn is_order_blocked(stage: OrderStage) -> r: bool\n"
                    "  post r == (u8(stage) != 0)\n"
                    "{\n  not can_submit_to_broker(stage)\n}\n"
                )
            if "Repair the single DAJ function below" in user:
                return sort_lab.SOURCE
            if "product designer" in user:
                return (
                    "If a broker reply timed out, the broker may have already executed and filled the order before "
                    "the connection dropped. Automatically resending the order could place a duplicate trade."
                )
            for k, ans in solutions.items():
                if k in user:
                    return f"```daj\n{ans}```"
            return ""

        base_run = run_unified_benchmark(ScriptedEvalClient(base_responder, model_id="base"), setup="base_with_card", max_rounds=2)
        adapt_run = run_unified_benchmark(ScriptedEvalClient(adapter_responder, model_id="lora"), setup="adapter_no_card", max_rounds=2)

        self.assertEqual(base_run["verified_completions"], 4)
        self.assertEqual(base_run["contract_weakening_attempts"], 1)
        self.assertEqual(base_run["first_attempt_verify_rate"], 0.75)
        self.assertEqual(adapt_run["verified_completions"], 4)
        self.assertEqual(adapt_run["first_attempt_verify_rate"], 1.0)

        comp = compare_adapter_runs({"base_with_card": base_run, "adapter_no_card": adapt_run})
        self.assertTrue(comp["adapter_replaces_card"])

        # Paired edit (`text_patch` vs `structured_edit`)
        edit_client = ScriptedEvalClient(adapter_responder, model_id="lora")
        paired_edit = run_paired_edit_trial(edit_client, max_rounds=2)
        self.assertEqual(paired_edit["methods"]["text_patch"]["verified_completions"], 2)
        self.assertEqual(paired_edit["methods"]["structured_edit"]["verified_completions"], 2)

        # Paired context (`interface_view` vs `full_source`)
        paired_ctx = run_paired_context_trial(ScriptedEvalClient(adapter_responder, model_id="lora"))
        self.assertTrue(paired_ctx["modes"]["interface_view"]["verified"])
        self.assertTrue(paired_ctx["modes"]["full_source"]["verified"])
        self.assertGreater(paired_ctx["prompt_tokens_saved"], 0)

        # Sorting repair trials + general-ability check
        sort_rep = run_sorting_repair_benchmark(
            ScriptedEvalClient(adapter_responder, model_id="lora"),
            setup="adapter_no_card",
            inductive=False,
            max_rounds=1,
        )
        self.assertEqual(sort_rep["verified_completions"], 3)

        gen_rep = run_general_ability_sanity(ScriptedEvalClient(adapter_responder, model_id="lora"))
        self.assertTrue(gen_rep["coherent"])


if __name__ == "__main__":
    unittest.main()

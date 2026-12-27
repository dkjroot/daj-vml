"""Tests for Pillar VI — TCB Hardening (Milestones 44–46):
  - Milestone 44: `.dajcert` proof certificates & 100% solver-free independent checker
  - Milestone 45: Mechanised small-step operational semantics (Progress + Preservation)
                  & content-addressed modular proof cache
  - Milestone 46: Spec-derived property-based testing, counterexample shrinking, and
                  differential big-step / small-step / Wasmtime / ISO C99 fuzzer
"""

from __future__ import annotations

from contextlib import redirect_stdout
import copy
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cert_checker import CertError, check_certificate
from certificates import generate_certificate
from core_check import validate, validate_rule
from core_semantics import compare_big_and_small_step, run_small_step
import daj
from domain_core import Checker, typed_domain
from domain_lab import ORDERS
from domain_library import Catalogue
from parser import parse
from proof_cache import ProofCache
from proptest import fuzz_differential, generate_valid_inputs, proptest_function, shrink_counterexample
from tree import Diagnostic


HERE = Path(__file__).resolve().parent


class Pillar6HardeningTests(unittest.TestCase):

    def test_solver_free_certificate_checker_and_tamper_rejection(self):
        types_src = (
            "type Percent = u8 valid 0 <= it <= 100\n"
            "type FeeErr = over_cap\n"
        )
        clamp_spec = (
            "fn clamp_fee(raw: u32, cap: Percent) -> r: u32\n"
            "  pre raw <= 10000\n"
            "  post r <= u32(u8(cap)) and r <= raw\n"
        )
        clamp_body = (
            "fn clamp_fee(raw: u32, cap: Percent) -> r: u32\n"
            "  pre raw <= 10000\n"
            "  post r <= u32(u8(cap)) and r <= raw\n"
            "{\n"
            "  let limit: u32 = u32(u8(cap));\n"
            "  min(raw, limit)\n"
            "}\n"
        )
        cert_clamp = generate_certificate(clamp_body, spec_source=clamp_spec, types_source=types_src)
        rep1 = check_certificate(cert_clamp, clamp_body, spec_source=clamp_spec, types_source=types_src)
        self.assertEqual(rep1["status"], "certified")
        self.assertFalse(rep1["solver_used"])
        self.assertGreaterEqual(rep1["obligations_checked"], 2)

        # Also certify a loop with invariant entry, preservation, measure nonnegativity & descent!
        loop_body = (
            "fn sum_steps(n: u32) -> r: u32\n"
            "  pre n <= 100\n"
            "  post r == 2 * n\n"
            "{\n"
            "  let mut acc: u32 = 0;\n"
            "  for i in 0..n\n"
            "    inv acc == 2 * i\n"
            "  {\n"
            "    acc = acc + 2;\n"
            "  }\n"
            "  acc\n"
            "}\n"
        )
        cert_loop = generate_certificate(loop_body)
        rep_loop = check_certificate(cert_loop, loop_body)
        self.assertEqual(rep_loop["status"], "certified")
        self.assertGreaterEqual(rep_loop["obligations_checked"], 5)

        # Also certify a checked result + match function!
        res_body = (
            "fn checked_fee(raw: u32, cap: Percent) -> r: Percent!FeeErr\n"
            "  post r is ok(v) => u32(u8(v)) == raw\n"
            "{\n"
            "  if raw <= u32(u8(cap)) {\n"
            "    ok(Percent(u8(raw)))\n"
            "  } else {\n"
            "    err(over_cap)\n"
            "  }\n"
            "}\n"
        )
        cert_res = generate_certificate(res_body, types_source=types_src)
        self.assertEqual(check_certificate(cert_res, res_body, types_source=types_src)["status"], "certified")

        # Hard proof that cert_checker NEVER imports z3 directly or transitively:
        # Block `z3` in sys.modules in a fresh Python interpreter and verify cert_loop!
        with tempfile.TemporaryDirectory() as tmp:
            cert_path = Path(tmp) / "sum_steps.dajcert"
            src_path = Path(tmp) / "sum_steps.daj"
            cert_path.write_text(json.dumps(cert_loop), encoding="utf-8")
            src_path.write_text(loop_body, encoding="utf-8")
            probe_code = (
                "import sys, json\n"
                "sys.modules['z3'] = None\n"
                "import cert_checker\n"
                "assert 'z3' not in sys.modules or sys.modules['z3'] is None\n"
                f"cert = json.loads(open({str(cert_path)!r}, encoding='utf-8').read())\n"
                f"src = open({str(src_path)!r}, encoding='utf-8').read()\n"
                "rep = cert_checker.check_certificate(cert, src)\n"
                "assert rep['status'] == 'certified' and rep['solver_used'] is False\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", probe_code],
                cwd=str(HERE),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            # Test CLI `daj certify` and `daj certify --check-cert`
            cli_cert = Path(tmp) / "cli.dajcert"
            with redirect_stdout(StringIO()):
                rc_gen = daj.main(["certify", str(src_path), "--out", str(cli_cert), "--json"])
                self.assertEqual(rc_gen, 0)
                rc_chk = daj.main(["certify", str(src_path), "--check-cert", str(cli_cert)])
                self.assertEqual(rc_chk, 0)

        def find_rule(cert_obj: dict, target_rule: str) -> dict:
            def visit(node: dict) -> dict | None:
                if node.get("rule") == target_rule:
                    return node
                for sub in node.get("branches", []):
                    hit = visit(sub)
                    if hit is not None:
                        return hit
                for k in ("if_true", "if_false"):
                    if isinstance(node.get(k), dict):
                        hit = visit(node[k])
                        if hit is not None:
                            return hit
                return None
            for ob in cert_obj["obligations"]:
                found = visit(ob["proof"])
                if found is not None:
                    return found
            raise AssertionError(f"no {target_rule} node found in certificate")

        # Tamper 1: Alter a constant in `.daj` source
        with self.assertRaises(CertError) as ctx1:
            check_certificate(cert_loop, loop_body.replace("acc + 2", "acc + 3"))
        self.assertEqual(ctx1.exception.code, "E-CERT-TAMPERED")

        # Tamper 2: Drop an obligation from `.dajcert`
        bad_drop = copy.deepcopy(cert_loop)
        bad_drop["obligations"].pop()
        with self.assertRaises(CertError) as ctx2:
            check_certificate(bad_drop, loop_body)
        self.assertEqual(ctx2.exception.code, "E-CERT-INCOMPLETE")

        # Tamper 3: Corrupt a Farkas multiplier so variable coefficients fail to cancel
        bad_farkas = copy.deepcopy(cert_loop)
        farkas_node = find_rule(bad_farkas, "farkas")
        farkas_node["terms"][0][1] += 7
        with self.assertRaises(CertError) as ctx3:
            check_certificate(bad_farkas, loop_body)
        self.assertEqual(ctx3.exception.code, "E-CERT-FARKAS")

        # Tamper 4: Non-positive Farkas multiplier
        bad_zero_w = copy.deepcopy(cert_loop)
        farkas_node2 = find_rule(bad_zero_w, "farkas")
        farkas_node2["terms"][0][1] = 0
        with self.assertRaises(CertError) as ctx4:
            check_certificate(bad_zero_w, loop_body)
        self.assertEqual(ctx4.exception.code, "E-CERT-FARKAS")

        # Tamper 5: Remove a branch from a `split_or` proof node
        bad_split = copy.deepcopy(cert_clamp)
        split_node = find_rule(bad_split, "split_or")
        split_node["branches"].pop()
        with self.assertRaises(CertError) as ctx5:
            check_certificate(bad_split, clamp_body, spec_source=clamp_spec, types_source=types_src)
        self.assertEqual(ctx5.exception.code, "E-CERT-SPLIT")

    def test_small_step_progress_preservation_and_big_step_equivalence(self):
        # 1. Verify small-step Progress, Preservation, and big-step equivalence across real catalogue functions!
        cat = Catalogue.load(ORDERS.manifest.parent.parent / "transactions" / "transactions.toml")
        for fn_name in sorted(cat.functions):
            fn = cat.functions[fn_name]
            sample = cat.records[fn_name]["sample"]
            cmp_rep = compare_big_and_small_step(fn, sample, cat.types, cat.functions)
            self.assertTrue(cmp_rep["equivalent"], f"small-step mismatch on {fn_name}: {cmp_rep}")
            self.assertGreater(cmp_rep["small_step"].steps, 0)
            self.assertEqual(cmp_rep["small_step"].progress_verified,
                             cmp_rep["small_step"].preservation_verified)

        # 2. Verify small-step semantics on atomic rollback on error & mutable arrays + loops
        arr_src = (
            "fn prefix_double[n](xs: [n]u32) -> r: [n]u32\n"
            "  pre all k in 0..n: xs[k] <= 1000\n"
            "  post all k in 0..n: r[k] == 2 * xs[k]\n"
            "{\n"
            "  let mut out: [n]u32 = xs;\n"
            "  for i in 0..n\n"
            "    inv all k in 0..i: out[k] == 2 * xs[k]\n"
            "  {\n"
            "    out[i] = 2 * xs[i];\n"
            "  }\n"
            "  out\n"
            "}\n"
        )
        fn_arr = Checker({}, {}).function(parse(arr_src, domain=True).children[0])
        validate(fn_arr, {}, {})
        rep_arr = compare_big_and_small_step(fn_arr, {"xs": [3, 0, 17, 250]}, {}, {})
        self.assertTrue(rep_arr["equivalent"])
        self.assertEqual(rep_arr["small_step"].result, [6, 0, 34, 500])

        # 3. Verify clean Fault transitions (DIV_ZERO, OVERFLOW, BOUNDS, FUEL) match big-step Machine!
        fault_cases = [
            ("fn bad_div(x: u32, y: u32) -> r: u32\n  post true\n{\n  x / y\n}\n",
             {"x": 10, "y": 0}, "DIV_ZERO", 1000),
            ("fn bad_ovf(x: u8) -> r: u8\n  post true\n{\n  x + 10\n}\n",
             {"x": 250}, "OVERFLOW", 1000),
            ("fn bad_idx[n](xs: [n]u32, i: u32) -> r: u32\n  post true\n{\n  xs[i]\n}\n",
             {"xs": [1, 2], "i": 5}, "BOUNDS", 1000),
            ("fn bad_fuel(n: u32) -> r: u32\n  post true\n{\n  let mut s: u32 = 0;\n  for i in 0..n\n    inv s >= 0\n  {\n    s = wrap_add(s, i);\n  }\n  s\n}\n",
             {"n": 50}, "FUEL", 12),
        ]
        for src, inp, expected_fault, fuel in fault_cases:
            f = Checker({}, {}).function(parse(src, domain=True).children[0])
            cmp_f = compare_big_and_small_step(f, inp, {}, {}, fuel=fuel)
            self.assertEqual(cmp_f["small_step"].status, "fault")
            self.assertEqual(cmp_f["small_step"].fault_code, expected_fault)
            self.assertEqual(cmp_f["big_fault"], expected_fault)

    def test_content_addressed_proof_cache_and_modular_invalidation(self):
        def build_pair(rate_rule: str, helper_body_expr: str, helper_post: str):
            tmap = {}
            t_node = parse(f"type Rate = u32 valid {rate_rule}\n", fragment="types", domain=True).children[0]
            dom = typed_domain(t_node, tmap)
            validate_rule(dom, tmap)
            tmap[dom.name] = dom

            h_src = (
                f"fn scale_rate(r: Rate) -> y: u32\n"
                f"  post {helper_post}\n"
                f"{{\n"
                f"  {helper_body_expr}\n"
                f"}}\n"
            )
            h_fn = Checker(tmap, {}).function(parse(h_src, domain=True).children[0])
            validate(h_fn, tmap, {})
            headers = {"scale_rate": h_fn}

            c_src = (
                "fn apply_with_base(base: u32, r: Rate) -> total: u32\n"
                "  pre base <= 1000\n"
                "  post total >= base\n"
                "{\n"
                "  base + scale_rate(r)\n"
                "}\n"
            )
            c_fn = Checker(tmap, headers).function(parse(c_src, domain=True).children[0])
            validate(c_fn, tmap, headers)
            return tmap, headers, h_fn, c_fn

        with tempfile.TemporaryDirectory() as tmp:
            cache = ProofCache(Path(tmp) / "proof_cache")

            # Run 1: Cold cache -> 2 misses, 2 solver calls
            t1, hdr1, h1, c1 = build_pair("it <= 100", "u32(r) + u32(r)", "y == 2 * u32(r)")
            r_h1 = cache.verify(h1, t1, {}, {})
            r_c1 = cache.verify(c1, t1, hdr1, {"scale_rate": h1})
            self.assertEqual(r_h1["proof"], "checked")
            self.assertEqual(r_c1["proof"], "checked")
            self.assertEqual((cache.hits, cache.misses, cache.solver_calls), (0, 2, 2))

            # Run 2: Identical -> 2 cache hits, 0 new solver calls
            r_h2 = cache.verify(h1, t1, {}, {})
            r_c2 = cache.verify(c1, t1, hdr1, {"scale_rate": h1})
            self.assertEqual(r_h2["proof"], "cached")
            self.assertEqual(r_c2["proof"], "cached")
            self.assertEqual((cache.hits, cache.misses, cache.solver_calls), (2, 2, 2))

            # Run 3: Change ONLY helper's BODY (`u32(r) + u32(r)` -> `2 * u32(r)`), keeping contract identical!
            # Helper must re-verify (`body_rev`), while CALLER MUST HIT CACHE (0 solver calls for caller)!
            t3, hdr3, h3, c3 = build_pair("it <= 100", "2 * u32(r)", "y == 2 * u32(r)")
            r_h3 = cache.verify(h3, t3, {}, {})
            r_c3 = cache.verify(c3, t3, hdr3, {"scale_rate": h3})
            self.assertEqual(r_h3["proof"], "checked")
            self.assertEqual(r_h3["invalidation_reasons"], ["body_rev"])
            self.assertEqual(r_c3["proof"], "cached")
            self.assertEqual(r_c3["solver_calls"], 0)

            # Run 4: Change helper's CONTRACT (`y == 2 * u32(r)` -> `y >= u32(r)`) -> caller invalidates on `callee_contracts`!
            t4, hdr4, h4, c4 = build_pair("it <= 100", "2 * u32(r)", "y >= u32(r) and y <= 200")
            r_h4 = cache.verify(h4, t4, {}, {})
            r_c4 = cache.verify(c4, t4, hdr4, {"scale_rate": h4})
            self.assertEqual(r_h4["proof"], "checked")
            self.assertIn("contract_rev", r_h4["invalidation_reasons"])
            self.assertEqual(r_c4["proof"], "checked")
            self.assertEqual(r_c4["invalidation_reasons"], ["callee_contracts"])

            # Run 5: Change nominal type Rate's validation rule (`it <= 100` -> `it <= 50`) -> invalidates on `type_revs`!
            t5, hdr5, h5, c5 = build_pair("it <= 50", "2 * u32(r)", "y >= u32(r) and y <= 200")
            r_h5 = cache.verify(h5, t5, {}, {})
            self.assertEqual(r_h5["proof"], "checked")
            self.assertEqual(r_h5["invalidation_reasons"], ["type_revs"])

    def test_proptest_generation_and_counterexample_shrinking(self):
        # 1. Valid function passes proptest across diverse generated inputs
        good_src = (
            "fn bounded_blend(a: u32, b: u32) -> r: u32\n"
            "  pre a <= 500 and b <= 500 and a <= b\n"
            "  post a <= r and r <= b\n"
            "{\n"
            "  (a + b) / 2\n"
            "}\n"
        )
        fn_good = Checker({}, {}).function(parse(good_src, domain=True).children[0])
        samples = generate_valid_inputs(fn_good, {}, count=12)
        self.assertGreaterEqual(len(samples), 8)
        self.assertEqual(len({json.dumps(s, sort_keys=True) for s in samples}), len(samples))
        rep_good = proptest_function(fn_good, {}, {}, count=12)
        self.assertEqual(rep_good["status"], "passed")

        # 2. Buggy function with large failing witness shrinks deterministically to minimal counterexample!
        buggy_src = (
            "fn buggy_discount[n](xs: [n]u32, bonus: u32) -> r: u32\n"
            "  pre bonus >= 5 and bonus <= 1000\n"
            "  post r <= 50\n"
            "{\n"
            "  if len(xs) >= 2 {\n"
            "    xs[0] + xs[1] + bonus\n"
            "  } else {\n"
            "    0\n"
            "  }\n"
            "}\n"
        )
        fn_buggy = Checker({}, {}).function(parse(buggy_src, domain=True).children[0])
        from domain_run import Machine
        machine = Machine({}, {})

        def check_buggy(inp):
            try:
                machine.run(fn_buggy, inp)
                return True, "", ""
            except Diagnostic as exc:
                return False, exc.code, exc.message

        large_failing = {"xs": [420, 915, 777, 888, 999], "bonus": 640}
        shrunk = shrink_counterexample(fn_buggy, {}, large_failing, check_buggy)
        self.assertEqual(shrunk.failure_code, "POSTCONDITION")
        # Must shrink array length from 5 down to 2 (the minimum needed to trigger `len(xs) >= 2`)
        # and shrink bonus down toward 5 while keeping `xs[0] + xs[1] + bonus > 50`!
        self.assertEqual(len(shrunk.minimal["xs"]), 2)
        self.assertGreater(shrunk.steps, 2)
        self.assertLess(sum(shrunk.minimal["xs"]) + shrunk.minimal["bonus"],
                        sum(large_failing["xs"]) + large_failing["bonus"])
        self.assertEqual(sum(shrunk.minimal["xs"]) + shrunk.minimal["bonus"], 51)

    def test_differential_fuzzer_across_big_small_wasm_and_c99(self):
        report = fuzz_differential(programs=16, seed=2026, check_wasm=True, check_c99=True)
        self.assertEqual(report["status"], "clean")
        self.assertEqual(report["programs_fuzzed"], 16)
        self.assertEqual(report["executions_compared"], 80)
        self.assertEqual(report["wasm_executions_matched"], 80)
        self.assertEqual(report["c99_modules_ub_audited"], 16)
        self.assertGreater(report["small_step_reductions_verified"], 500)


if __name__ == "__main__":
    unittest.main()

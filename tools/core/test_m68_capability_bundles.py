"""Milestone 68 regression tests: capability bundles (`bundle Name { ... }`),
field narrowing & attenuation, expanded `daj view` rendering, `daj check --fast`
support, Core/Wasm/C99 parity, and offline 5-tokenizer `tokcost` paired trial.
"""

from __future__ import annotations

import json
from pathlib import Path
import unittest
from tree import Diagnostic

from c_emit import qualify_c_backend
from cap_bundles import (
    pack_bundle_state,
    run_capability_bundle_trial,
    unpack_bundle_state,
)
from domain_library import Catalogue
from fast_check import FastEditSession
from fmt import format_source
from interface_view import build_interface_view
from one_wasm import Image


BUNDLE_SERVICE_DAJ = """\
type EditErr = over_quota | rev_limit
type DocRow = {title: u32, rev: u32} valid rev <= 1000
type AuditRow = {last_doc: u32, count: u32} valid count <= 1000
type QuotaRow = {limit: u32, used: u32} valid used <= limit

cap Docs model docs: [4]DocRow
cap Audit model entries: [4]AuditRow
cap Quota model limits: [2]QuotaRow

bundle ServiceCaps {
  docs: &Docs,
  audit: &Audit,
  quota: &read Quota,
}

@guaranteed
fn quota_allows(quota: &read Quota) -> r: bool
  post r == (quota.limits[0].used < quota.limits[0].limit)
{
  quota.limits[0].used < quota.limits[0].limit
}

fn store_doc_title(docs: &Docs, id: u32, title: u32) -> r: u32 ! EditErr
  pre id < 4
  changes docs.docs[id].title, docs.docs[id].rev
  post r is ok(v) => v == docs.docs[id].rev and docs.docs[id].title == title
{
  if docs.docs[id].rev >= 1000 {
    return err(rev_limit);
  }
  let next_rev: u32 = docs.docs[id].rev + 1;
  docs.docs[id].title = title;
  docs.docs[id].rev = next_rev;
  ok(next_rev)
}

fn record_audit(audit: &Audit, id: u32) -> r: u32 ! EditErr
  pre id < 4
  changes audit.entries[id].last_doc, audit.entries[id].count
  post r is ok(c) => c == audit.entries[id].count and audit.entries[id].last_doc == id and c >= 1
{
  if audit.entries[id].count >= 1000 {
    return err(rev_limit);
  }
  let c: u32 = audit.entries[id].count + 1;
  audit.entries[id].last_doc = id;
  audit.entries[id].count = c;
  ok(c)
}

fn apply_doc_edit(caps: &ServiceCaps, id: u32, title: u32) -> r: u32 ! EditErr
  pre id < 4
  changes caps.docs.docs[id].title, caps.docs.docs[id].rev, caps.audit.entries[id].last_doc, caps.audit.entries[id].count
  post r is ok(v) => v == caps.docs.docs[id].rev and caps.docs.docs[id].title == title
{
  if not quota_allows(&read caps.quota) {
    return err(over_quota);
  }
  let rev: u32 = try store_doc_title(&caps.docs, id, title);
  let ac: u32 = try record_audit(&caps.audit, id);
  if ac == 0 {
    return err(rev_limit);
  }
  ok(rev)
}

fn route_doc_edit(caps: &ServiceCaps, id: u32, title: u32, dry_run: bool) -> r: u32 ! EditErr
  pre id < 4
  changes caps.docs.docs[id].title, caps.docs.docs[id].rev, caps.audit.entries[id].last_doc, caps.audit.entries[id].count
  post r is ok(v) => (not dry_run => v == caps.docs.docs[id].rev and caps.docs.docs[id].title == title)
  post r is ok(v) => (dry_run => v == old(caps.docs.docs[id].rev))
{
  if dry_run {
    if not quota_allows(&read caps.quota) {
      return err(over_quota);
    }
    return ok(caps.docs.docs[id].rev);
  }
  apply_doc_edit(&caps, id, title)
}

@guaranteed
fn inspect_doc_and_quota(caps: &read ServiceCaps, id: u32) -> r: u32
  pre id < 4
  post r == caps.docs.docs[id].title
{
  if quota_allows(&read caps.quota) {
    caps.docs.docs[id].title
  } else {
    caps.docs.docs[id].title
  }
}
"""


def _find_main_agent_docs() -> Path | None:
    here = Path(__file__).resolve()
    for anc in here.parents:
        cand = anc / "agent_docs"
        if cand.is_dir() and (anc / ".git").is_dir():
            return cand
    return None


class Milestone68CapabilityBundlesTests(unittest.TestCase):
    def test_bundle_compilation_narrowing_and_core_wasm_c99_parity(self) -> None:
        formatted = format_source(BUNDLE_SERVICE_DAJ)
        self.assertEqual(formatted, format_source(formatted))

        cat = Catalogue.from_module(BUNDLE_SERVICE_DAJ, module_name="bundle_service")
        self.assertIn("ServiceCaps", cat.ctx.bundles)

        init_components = {
            "docs": {"docs": [{"title": 10 + i, "rev": i} for i in range(4)]},
            "audit": {"entries": [{"last_doc": 0, "count": 0} for _ in range(4)]},
            "quota": {"limits": [{"limit": 5, "used": 2}, {"limit": 5, "used": 0}]},
        }
        packed = pack_bundle_state(cat, "ServiceCaps", init_components)

        # 1. Execute via Core interpreter
        core_out = cat.run(
            "route_doc_edit",
            {"caps": packed, "id": 2, "title": 777, "dry_run": False},
        )
        self.assertEqual(core_out["result"], {"ok": 3})
        unpacked_core = unpack_bundle_state(cat, "ServiceCaps", core_out["state"]["caps"])
        self.assertEqual(unpacked_core["docs"]["docs"][2], {"title": 777, "rev": 3})
        self.assertEqual(unpacked_core["audit"]["entries"][2], {"last_doc": 2, "count": 1})
        self.assertEqual(unpacked_core["quota"]["limits"][0], {"limit": 5, "used": 2})

        # 2. Execute read-only bundle loan via Wasmtime Cranelift JIT (requiring explicit `grant="ServiceCaps"`)
        with self.assertRaises(Diagnostic) as ungranted_ctx:
            Image(cat, "inspect_doc_and_quota")
        self.assertEqual(ungranted_ctx.exception.code, "CAPABILITY")
        wasm_ro = Image(cat, "inspect_doc_and_quota", grant="ServiceCaps").run(
            {"caps": core_out["state"]["caps"], "id": 2}
        )
        core_ro = cat.run(
            "inspect_doc_and_quota",
            {"caps": core_out["state"]["caps"], "id": 2},
        )
        self.assertEqual(wasm_ro, core_ro["result"])
        self.assertEqual(wasm_ro, 777)

        # 3. Qualify Audited ISO C99 output for both mutable and read-only bundle entry points
        c_rw = qualify_c_backend(
            "",
            [
                {"caps": pack_bundle_state(cat, "ServiceCaps", init_components), "id": 2, "title": 777, "dry_run": False},
                {"caps": pack_bundle_state(cat, "ServiceCaps", init_components), "id": 2, "title": 777, "dry_run": True},
            ],
            fn_name="route_doc_edit",
            catalogue=cat,
        )
        self.assertIn("AuditedC99", c_rw["compared"])
        self.assertEqual(c_rw["cases_checked"], 2)
        c_ro = qualify_c_backend(
            "",
            [{"caps": pack_bundle_state(cat, "ServiceCaps", init_components), "id": 2}],
            fn_name="inspect_doc_and_quota",
            catalogue=cat,
        )
        self.assertIn("AuditedC99", c_ro["compared"])
        self.assertEqual(c_ro["cases_checked"], 1)

        # 4. Verify quota rejection leaves mutable capabilities untouched
        exhausted_components = {
            **init_components,
            "quota": {"limits": [{"limit": 5, "used": 5}, {"limit": 5, "used": 0}]},
        }
        denied_out = cat.run(
            "route_doc_edit",
            {"caps": pack_bundle_state(cat, "ServiceCaps", exhausted_components), "id": 1, "title": 999, "dry_run": False},
        )
        self.assertEqual(denied_out["result"], {"err": "over_quota"})
        unpacked_denied = unpack_bundle_state(cat, "ServiceCaps", denied_out["state"]["caps"])
        self.assertEqual(unpacked_denied["docs"]["docs"][1], {"title": 11, "rev": 1})
        self.assertEqual(unpacked_denied["audit"]["entries"][1], {"last_doc": 0, "count": 0})

    def test_expanded_interface_view_and_fast_edit_session(self) -> None:
        cat = Catalogue.from_module(BUNDLE_SERVICE_DAJ, module_name="bundle_view_test")
        src_view = build_interface_view(BUNDLE_SERVICE_DAJ)
        cat_view = build_interface_view(None, catalogue=cat)

        for view in (src_view, cat_view):
            iface = view["interface"]
            self.assertIn("bundle ServiceCaps {docs: &Docs, audit: &Audit, quota: &read Quota}", iface)
            self.assertIn(
                "caps: &ServiceCaps {docs: &Docs @ref, audit: &Audit @ref, quota: &read Quota @observe} @ref",
                iface,
            )
            # Borrowing `&read ServiceCaps` attenuates EVERY constituent field to `@observe`!
            self.assertIn(
                "caps: &read ServiceCaps {docs: &read Docs @observe, audit: &read Audit @observe, quota: &read Quota @observe} @observe",
                iface,
            )
            route_meta = next(f for f in view["functions"] if f["name"] == "route_doc_edit")
            self.assertEqual(
                [(c["capability"], c["mode"]) for c in route_meta["capabilities"]],
                [("&Docs", "@ref"), ("&Audit", "@ref"), ("&read Quota", "@observe")],
            )
            ro_meta = next(f for f in view["functions"] if f["name"] == "inspect_doc_and_quota")
            self.assertEqual(
                [(c["capability"], c["mode"]) for c in ro_meta["capabilities"]],
                [("&read Docs", "@observe"), ("&read Audit", "@observe"), ("&read Quota", "@observe")],
            )

        # Incremental fast edit session on a `bundle` module
        sess = FastEditSession()
        r1, _ = sess.check_source(BUNDLE_SERVICE_DAJ, module_name="b_fast", prove=True)
        self.assertTrue(r1["verified"])

        # No-op edit reuses 100%
        r2, _ = sess.check_source(BUNDLE_SERVICE_DAJ, module_name="b_fast", prove=False)
        self.assertTrue(r2["verified"])
        self.assertEqual(r2["rechecked_declarations"], [])

        # Body edit on `route_doc_edit` rechecks only `route_doc_edit` and marks its proof `"open"`
        edited = BUNDLE_SERVICE_DAJ.replace(
            "  apply_doc_edit(&caps, id, title)",
            "  let out: u32 = try apply_doc_edit(&caps, id, title);\n  ok(out)",
        )
        r3, _ = sess.check_source(edited, module_name="b_fast", prove=False)
        self.assertTrue(r3["frontend_ok"])
        self.assertFalse(r3["verified"])
        self.assertEqual(r3["rechecked_declarations"], ["route_doc_edit"])
        self.assertEqual(r3["open_proofs"], ["route_doc_edit"])

    def test_offline_tokcost_and_adversarial_attenuation_trial(self) -> None:
        report = run_capability_bundle_trial(verify_with_z3=True)
        self.assertEqual(
            report["panel_tokenizers_loaded"],
            ["cl100k", "o200k", "qwen", "tekken", "deepseek"],
        )
        self.assertEqual(len(report["adversarial_attenuation_and_frame_checks"]), 6)
        self.assertTrue(all(c["passed"] for c in report["adversarial_attenuation_and_frame_checks"]))
        self.assertIsNone(report["findings"]["full_source_breakeven_hops_2_caps"])
        self.assertEqual(report["findings"]["full_source_breakeven_hops_3_caps"], 5)
        self.assertEqual(report["findings"]["full_source_breakeven_hops_4_caps"], 3)
        self.assertLess(report["findings"]["shorthand_3caps_3hops_delta_pct"], 0.0)
        four_cap_5 = next(
            r for r in report["token_cost_matrix"]
            if r["num_capabilities"] == 4 and r["call_chain_hops"] == 5
        )
        self.assertLess(four_cap_5["full_source_mean_delta_pct"], 0.0)

        agent_docs = _find_main_agent_docs()
        if agent_docs is not None:
            out_path = agent_docs / "m68_capability_bundle_trial.json"
            out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    unittest.main()

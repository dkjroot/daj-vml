"""Regression suite for Milestone 25 (Phase 6): Guarded[T, P], Secret[T], once decisions, and revocation."""

from copy import deepcopy
import unittest

from desk import EXAMPLES
from fmt import format_source
from guarded import GuardedCatalogue
from tree import Diagnostic


ACCESS_MANIFEST = EXAMPLES / "access" / "access.toml"


def _acl_state(*, active0=True, grantee0=20, version0=3, auditor=99, auditor_enabled=True):
    row0 = dict(owner=10, grantee=grantee0, active=active0, version=version0,
                auditor=auditor, auditor_enabled=auditor_enabled)
    row1 = dict(owner=30, grantee=30, active=True, version=1,
                auditor=auditor, auditor_enabled=auditor_enabled)
    return dict(rows=[row0, row1])


class GuardedDataAndRevocationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = GuardedCatalogue.load(ACCESS_MANIFEST)

    def test_authorised_document_view_and_unauthorised_denial_core_and_wasm(self):
        gate = _acl_state(active0=True, grantee0=20)
        doc = dict(id=0, version=3, body=777)

        for wasm in (False, True):
            # Owner (10) and active grantee (20) succeed; outsider (40) is denied.
            self.assertEqual(self.cat.run("view_doc", dict(gate=gate, viewer=10, doc_id=0, doc=doc), wasm=wasm),
                             {"ok": 777})
            self.assertEqual(self.cat.run("view_doc", dict(gate=gate, viewer=20, doc_id=0, doc=doc), wasm=wasm),
                             {"ok": 777})
            self.assertEqual(self.cat.run("view_doc", dict(gate=gate, viewer=40, doc_id=0, doc=doc), wasm=wasm),
                             {"err": "denied"})

    def test_queued_export_denied_after_revocation_before_worker_release(self):
        # Step 1: Alice (viewer=20) queues an export while access is active.
        gate_at_enqueue = _acl_state(active0=True, grantee0=20, version0=3)
        doc = dict(id=0, version=3, body=4242)
        enqueued = self.cat.run("enqueue_export", dict(gate=gate_at_enqueue, viewer=20, doc_id=0), wasm=True)
        self.assertIn("ok", enqueued)
        decision = enqueued["ok"]

        # Step 2: Owner revokes Alice's access (grantee changed to owner 10) before the worker runs.
        gate_after_revoke = _acl_state(active0=True, grantee0=10, version0=3)
        for wasm in (False, True):
            denied_out = self.cat.run(
                "finish_export",
                dict(gate=gate_after_revoke, viewer=20, doc_id=0, doc=doc, dec=decision),
                wasm=wasm,
            )
            self.assertEqual(denied_out, {"err": "revoked"})

        # Step 3: Even without revocation, using Alice's decision for Bob (viewer=30) or doc 1 fails with mismatch.
        self.assertEqual(
            self.cat.run("finish_export",
                         dict(gate=gate_at_enqueue, viewer=30, doc_id=0, doc=doc, dec=decision),
                         wasm=True),
            {"err": "mismatch"},
        )

    def test_finish_after_revocation_permits_only_exact_pinned_disclosure(self):
        # Under PinnedExport (`finish_after_revocation = true`), enqueue captures version=3 for Alice (20).
        gate_at_enqueue = _acl_state(active0=True, grantee0=20, version0=3)
        pinned = self.cat.run("enqueue_pinned", dict(gate=gate_at_enqueue, viewer=20, doc_id=0), wasm=True)
        self.assertEqual(pinned, {"ok": {"viewer": 20, "doc_id": 0, "version": 3}})
        durable_dec = pinned["ok"]

        # Owner revokes Alice and later edits the document to version 4.
        doc_v3 = dict(id=0, version=3, body=8888)
        doc_v4 = dict(id=0, version=4, body=9999)

        for wasm in (False, True):
            # Exact (Alice=20, doc=0, version=3) finishes as authorised by the explicit rule:
            self.assertEqual(
                self.cat.run("finish_pinned", dict(viewer=20, doc=doc_v3, dec=durable_dec), wasm=wasm),
                {"ok": 8888},
            )
            # Newer version 4 -> rejected (`mismatch`)!
            self.assertEqual(
                self.cat.run("finish_pinned", dict(viewer=20, doc=doc_v4, dec=durable_dec), wasm=wasm),
                {"err": "mismatch"},
            )
            # Different recipient -> rejected (`mismatch`)!
            self.assertEqual(
                self.cat.run("finish_pinned", dict(viewer=10, doc=doc_v3, dec=durable_dec), wasm=wasm),
                {"err": "mismatch"},
            )

    def test_aggregate_policy_allows_authorised_auditor_and_denies_others(self):
        gate = _acl_state(auditor=99, auditor_enabled=True)
        d0 = dict(id=0, body=50)
        d1 = dict(id=1, body=150)
        self.assertEqual(
            self.cat.run("auditor_count", dict(gate=gate, viewer=99, d0=d0, d1=d1, threshold=100), wasm=True),
            {"ok": 1},
        )
        self.assertEqual(
            self.cat.run("auditor_count", dict(gate=gate, viewer=10, d0=d0, d1=d1, threshold=100), wasm=True),
            {"err": "denied"},
        )

    def test_rejects_response_leak_derived_count_leak_branch_log_leak_secret_and_double_once(self):
        types_src = (EXAMPLES / "access" / "types.daj").read_text(encoding="utf-8")
        policies = self.cat.policies

        def check_bad(spec_and_body: str, expected_code: str):
            ast_lines = spec_and_body.strip().splitlines()
            brace_idx = ast_lines.index("{")
            spec_s = "\n".join(ast_lines[:brace_idx]) + "\n"
            with self.assertRaises(Diagnostic) as ctx:
                GuardedCatalogue(policies, types_src, [(spec_s, spec_and_body)])
            self.assertEqual(ctx.exception.code, expected_code)

        # 1. Direct response disclosure without release
        check_bad(
            """
fn leak_direct(doc: ProtectedDoc) -> r: u32
  post r == inspect(doc.body)
{
  inspect(doc.body)
}
""",
            "DISCLOSURE",
        )

        # 2. Derived count disclosure under ReadDoc (which forbids aggregate declassification)
        check_bad(
            """
fn leak_count(d0: ProtectedDoc, d1: ProtectedDoc) -> r: u32
  post r <= 2
{
  let c0: u32 = if inspect(d0.body) > 10 { 1 } else { 0 };
  let c1: u32 = if inspect(d1.body) > 10 { 1 } else { 0 };
  c0 + c1
}
""",
            "DISCLOSURE",
        )

        # 3. Implicit flow: branching on guarded data and writing to unguarded capability log!
        check_bad(
            """
fn leak_via_log(sink: &AuditSink, doc: ProtectedDoc) -> r: u32
  changes sink.rows[0].last_code
  post r == 0
{
  if inspect(doc.body) > 100 {
    sink.rows[0].last_code = 1;
  } else {
    sink.rows[0].last_code = 0;
  }
  0
}
""",
            "DISCLOSURE",
        )

        # 4. Secret[T] inspection / release attempt -> SECRET_DISCLOSURE
        check_bad(
            """
fn leak_secret(v: VaultEntry) -> r: u64
  post true
{
  inspect(v.key)
}
""",
            "SECRET_DISCLOSURE",
        )

        # 5. Reusing a `once` Decision[ReadDoc] variable twice -> ONCE
        check_bad(
            """
fn reuse_once(gate: &read Acl, viewer: u32, doc: ProtectedDoc, dec: Decision[ReadDoc]) -> r: u32 ! AccessError
  pre doc.id == 0
  post true
{
  let first = try release[ReadDoc](&read gate, viewer, 0, doc.body, dec);
  let second = try release[ReadDoc](&read gate, viewer, 0, doc.body, dec);
  ok(first)
}
""",
            "ONCE",
        )

        # 6. Trying to mint a durable finish-after-revocation decision on ReadDoc (which forbids it) -> POLICY
        check_bad(
            """
fn illegal_durable(gate: &read Acl, viewer: u32) -> r: DurableDecision[ReadDoc] ! AccessError
  post true
{
  decide_durable[ReadDoc](&read gate, viewer, 0)
}
""",
            "POLICY",
        )

    def test_formatter_preserves_all_access_daj_files(self):
        for p in sorted((EXAMPLES / "access").glob("*.daj")):
            src = p.read_text(encoding="utf-8")
            self.assertEqual(format_source(src), src, f"non-canonical access file {p.name}")


if __name__ == "__main__":
    unittest.main()

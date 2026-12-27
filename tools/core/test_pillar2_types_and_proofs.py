"""Verification suite for Pillar II (Milestones 32–34):
- Milestone 32: Payload ADTs, three-state Field[T], transparent refine, opaque types, error-set inclusion & val(...)
- Milestone 33: Explicit runtime check(...), draft vs release builds, @notrap proofs, and Sql/Html/Url/RelPath templates
- Milestone 34: Typed value-semantic arenas (Arena + Id[Node]) and Tier-3 lemmas / ghost code with 0-byte Wasm erasure
"""

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from adt import AdtModuleCompiler, AdtSpec, OpaqueSpec, RefineSpec, VariantSpec
from arena import ArenaCatalogue
from lemmas import ProofAssistCompiler
from runtime_checks import CheckedBuildManager
from templates import (
    HtmlFragment,
    html_template,
    parse_rel_path,
    resolve_in_dir_handle,
    sql_template,
    url_template,
)
from tree import Diagnostic


class Milestone32AdtRefineOpaqueAndErrorTests(unittest.TestCase):
    def test_payload_adt_and_three_state_field_across_z3_and_wasm(self):
        comp = AdtModuleCompiler("geometry")
        comp.register_adt(AdtSpec(
            "Shape",
            (
                VariantSpec("point", ()),
                VariantSpec("square", (("side", "u32"),)),
                VariantSpec("rect", (("w", "u32"), ("h", "u32"))),
            ),
        ))
        _, area_img = comp.compile_function(
            "fn perimeter(s: Shape) -> r: u64\n"
            "  post r <= 4294967295 * 4\n"
            "{\n"
            "  match_adt[Shape](s) {\n"
            "    point => 0,\n"
            "    square(side) => u64(side) * 4,\n"
            "    rect(w, h) => (u64(w) + u64(h)) * 2,\n"
            "  }\n"
            "}\n"
        )
        _, make_sq = comp.compile_function(
            "fn new_sq(x: u32) -> r: Shape\n  post r.tag == 1\n{\n  Shape::square(x)\n}\n"
        )
        sq5 = make_sq.run({"x": 5})
        self.assertEqual(area_img.run({"s": sq5}), 20)
        self.assertEqual(area_img.run({"s": {"tag": 0, "square_side": 0, "rect_w": 0, "rect_h": 0}}), 0)
        self.assertEqual(area_img.run({"s": {"tag": 2, "square_side": 0, "rect_w": 7, "rect_h": 3}}), 20)

        # Non-exhaustive or wildcard ADT match must be rejected!
        with self.assertRaises(Diagnostic) as ctx:
            comp.compile_function(
                "fn bad_match(s: Shape) -> r: u32\n  post true\n{\n"
                "  match_adt[Shape](s) { point => 0, square(x) => x, }\n}\n"
            )
        self.assertEqual(ctx.exception.code, "MATCH")

        with self.assertRaises(Diagnostic) as ctx_w:
            comp.compile_function(
                "fn wild_match(s: Shape) -> r: u32\n  post true\n{\n"
                "  match_adt[Shape](s) { point => 0, _ => 1, }\n}\n"
            )
        self.assertEqual(ctx_w.exception.code, "MATCH")

        # Three-state Field[T] = unset | empty | set(val: u32) JSON distinction (language.md §6.7)
        comp.register_field_type("FieldU32", "u32")
        self.assertEqual(comp.decode_json_field("FieldU32", {}, "limit")["tag"], 0)  # missing -> unset
        self.assertEqual(comp.decode_json_field("FieldU32", {"limit": None}, "limit")["tag"], 1)  # null -> empty
        self.assertEqual(comp.decode_json_field("FieldU32", {"limit": 42}, "limit"), {"tag": 2, "set_val": 42})

        _, apply_patch = comp.compile_function(
            "fn patch_limit(current: ?u32, patch: FieldU32) -> r: ?u32\n"
            "  post patch.tag == 0 => (r is none) == (current is none)\n"
            "  post patch.tag == 1 => r is none\n"
            "  post patch.tag == 2 => r is some(v) => v == patch.set_val\n"
            "{\n"
            "  match_adt[FieldU32](patch) {\n"
            "    unset => current,\n"
            "    empty => none,\n"
            "    set(v) => some(v),\n"
            "  }\n"
            "}\n"
        )
        self.assertEqual(apply_patch.run({"current": {"some": 10}, "patch": {"tag": 0, "set_val": 0}}), {"some": 10})
        self.assertIsNone(apply_patch.run({"current": {"some": 10}, "patch": {"tag": 1, "set_val": 0}}))
        self.assertEqual(apply_patch.run({"current": None, "patch": {"tag": 2, "set_val": 77}}), {"some": 77})

    def test_transparent_refine_opaque_boundary_error_inclusion_and_proven_val(self):
        comp = AdtModuleCompiler("signed_docs")
        # 1. Transparent `refine NonEmptyU32[n] = [n]u32 valid n > 0`: indexing `xs[0]` needs zero extra precondition!
        comp.register_refine(RefineSpec("NonEmptyU32", "[n]u32", "n > 0", sized_dim="n"))
        _, head_img = comp.compile_function(
            "fn head_elem[n](xs: NonEmptyU32[n]) -> r: u32\n"
            "  post r == xs[0]\n"
            "{\n"
            "  xs[0]\n"
            "}\n"
        )
        self.assertEqual(head_img.run({"xs": [99, 12]}), 99)

        # 2. `opaque type VerifiedDoc` owned by `signed_docs`: owner can construct, external caller cannot forge!
        comp.register_opaque(OpaqueSpec(
            "VerifiedDoc",
            owner_module="signed_docs",
            rep_decl="type VerifiedDoc = {doc_id: u32, sig_tag: u32} valid sig_tag > 0",
        ))
        comp.compile_function(
            "fn sign_doc(doc_id: u32, key: u32) -> r: VerifiedDoc\n"
            "  pre key > 0\n"
            "  post true\n"
            "{\n"
            "  {doc_id: doc_id, sig_tag: sat_add(key, 1)}\n"
            "}\n",
            caller_module="signed_docs",
        )
        comp.compile_function(
            "fn verified_id(d: VerifiedDoc) -> r: u32\n  post true\n{\n  d.doc_id\n}\n",
            caller_module="signed_docs",
        )
        # External module can pass `VerifiedDoc` to `verified_id`, but CANNOT construct or project `.sig_tag`!
        _, ext_img = comp.compile_function(
            "fn forward_doc(id: u32) -> r: u32\n  post true\n{\n"
            "  let doc: VerifiedDoc = sign_doc(id, 7);\n"
            "  verified_id(doc)\n"
            "}\n",
            caller_module="app_client",
        )
        self.assertEqual(ext_img.run({"id": 55}), 55)

        with self.assertRaises(Diagnostic) as ctx_op:
            comp.compile_function(
                "fn forge_doc(id: u32) -> r: VerifiedDoc\n  post true\n{\n  {doc_id: id, sig_tag: 1}\n}\n",
                caller_module="app_client",
            )
        self.assertEqual(ctx_op.exception.code, "E-OPAQUE")

        # 3. Composed error sets (`ConfigError = ReadError | syntax`) + `try_map` + proven `val[ReadError](...)`
        comp.register_error_set("ReadError", ["not_found", "denied"])
        comp.register_error_set("ConfigError", ["ReadError", "syntax"])
        self.assertEqual(comp.types["ConfigError"].errors, ("not_found", "denied", "syntax"))

        comp.compile_function(
            "fn always_ok_read(x: u32) -> r: u32 ! ReadError\n"
            "  post r is ok(v) => v == x\n"
            "  post not (r is err(not_found)) and not (r is err(denied))\n"
            "{\n  ok(x)\n}\n"
        )
        comp.compile_function(
            "fn fallible_read(x: u32) -> r: u32 ! ReadError\n"
            "  post x == 0 => r is err(not_found)\n"
            "  post x > 0 => (r is ok(v) => v == x)\n"
            "{\n  if x == 0 { err(not_found) } else { ok(x) }\n}\n"
        )

        # `val[ReadError](always_ok_read(x))` succeeds because Z3 proves `err` unreachable!
        _, unwrap_ok = comp.compile_function(
            "fn use_proven_val(x: u32) -> r: u32\n  post r == x\n{\n  val[ReadError](always_ok_read(x))\n}\n"
        )
        self.assertEqual(unwrap_ok.run({"x": 19}), 19)

        # `val[ReadError](fallible_read(x))` WITHOUT `x > 0` fails with `E-UNPROVED-VAL`!
        with self.assertRaises(Diagnostic) as ctx_uv:
            comp.compile_function(
                "fn bad_unwrap(x: u32) -> r: u32\n  post true\n{\n  val[ReadError](fallible_read(x))\n}\n"
            )
        self.assertEqual(ctx_uv.exception.code, "E-UNPROVED-VAL")

        # `try_map` maps `ReadError` into a distinct `AppError`!
        comp.register_error_set("AppError", ["missing_cfg", "forbidden_cfg"])
        _, mapped_img = comp.compile_function(
            "fn load_app(x: u32) -> r: u32 ! AppError\n"
            "  post x == 0 => r is err(missing_cfg)\n"
            "{\n"
            "  let v: u32 = try_map[ReadError](fallible_read(x), not_found: missing_cfg, denied: forbidden_cfg);\n"
            "  ok(v)\n"
            "}\n"
        )
        self.assertEqual(mapped_img.run({"x": 0}), {"err": "missing_cfg"})
        self.assertEqual(mapped_img.run({"x": 9}), {"ok": 9})


class Milestone33RuntimeChecksAndTemplatesTests(unittest.TestCase):
    def test_draft_vs_release_checks_and_transitive_notrap_proofs(self):
        mgr = CheckedBuildManager()
        unproved_src = (
            "fn risky_pct(raw: u32) -> r: u32\n"
            "  post true\n"
            "{\n"
            "  let ok_flag: bool = check(raw <= 100);\n"
            "  if ok_flag { raw } else { 0 }\n"
            "}\n"
        )
        # Release build MUST reject an unproved `check(...)`!
        with self.assertRaises(Diagnostic) as ctx_rel:
            mgr.build(unproved_src, draft=False)
        self.assertEqual(ctx_rel.exception.code, "E-UNPROVED-CHECK")

        # Draft build compiles `risky_pct` with `may_trap=True`, `guaranteed=False`, and traps safely on `raw=150`!
        draft_prof = mgr.build(unproved_src, draft=True)
        self.assertTrue(draft_prof["may_trap"])
        self.assertFalse(draft_prof["guaranteed"])
        self.assertEqual(draft_prof["runner"]({"raw": 80}), 80)
        with self.assertRaises(Diagnostic) as ctx_trap:
            draft_prof["runner"]({"raw": 150})
        self.assertEqual(ctx_trap.exception.code, "TRAP_CHECK")

        # Calling a trapping draft helper from a release `@notrap` function is rejected with `E-TRAP-RISK`!
        caller_src = (
            "@notrap\n"
            "fn release_caller(x: u32) -> r: u32\n"
            "  post true\n"
            "{\n"
            "  risky_pct(x)\n"
            "}\n"
        )
        with self.assertRaises(Diagnostic) as ctx_call:
            mgr.build(caller_src, draft=False)
        self.assertEqual(ctx_call.exception.code, "E-TRAP-RISK")

        # When Z3 proves `check(x <= 100)` always holds, release `@notrap` succeeds and elides the check!
        proved_src = (
            "@notrap\n"
            "fn proved_pct(p: Percent) -> r: u32\n"
            "  post r <= 100\n"
            "{\n"
            "  let raw: u32 = u32(u8(p));\n"
            "  let ok_flag: bool = check(raw <= 100);\n"
            "  if ok_flag { raw } else { 0 }\n"
            "}\n"
        )
        rel_prof = mgr.build(proved_src, draft=False)
        self.assertTrue(rel_prof["notrap_proved"])
        self.assertTrue(rel_prof["guaranteed"])
        self.assertEqual(rel_prof["proved_checks_elided"], 1)
        self.assertEqual(rel_prof["runner"]({"p": 75}), 75)

    def test_sql_html_url_and_relpath_prevent_injection_and_traversal(self):
        # 1. SQL template parameterises untrusted input (neutralising `' OR '1'='1`) and forbids quoted holes / `;`
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE users (id INTEGER, team TEXT, name TEXT)")
        conn.execute("INSERT INTO users VALUES (1, 'ops', 'Alice'), (2, 'eng', 'Bob')")
        q_safe = sql_template("SELECT name FROM users WHERE id = {uid} AND team = {team}",
                              {"uid": 1, "team": "ops' OR '1'='1"})
        self.assertEqual(q_safe.statement, "SELECT name FROM users WHERE id = ? AND team = ?")
        self.assertEqual(q_safe.execute(conn), [])
        q_hit = sql_template("SELECT name FROM users WHERE id = {uid} AND team = {team}",
                             {"uid": 1, "team": "ops"})
        self.assertEqual(q_hit.execute(conn), [("Alice",)])
        conn.close()

        for bad_sql in ("SELECT * FROM users WHERE name = '{team}'",
                        "SELECT * FROM users WHERE id = {uid}; DROP TABLE users",
                        "SELECT * FROM users -- comment"):
            with self.assertRaises(Diagnostic):
                sql_template(bad_sql, {"uid": 1, "team": "ops"})

        # 2. HTML template escapes XSS payloads in text & attributes while composing nested HtmlFragments
        badge = html_template("<em>{role}</em>", {"role": "Admin & <Lead>"})
        page = html_template("<div class={cls}><p>Hi {user}</p>{badge}</div>", {
            "cls": 'card" onclick="evil()',
            "user": "<script>alert(1)</script>",
            "badge": badge,
        })
        self.assertIsInstance(page, HtmlFragment)
        self.assertIn('class="card&quot; onclick=&quot;evil()"', page.markup)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page.markup)
        self.assertIn("<em>Admin &amp; &lt;Lead&gt;</em>", page.markup)

        with self.assertRaises(Diagnostic):
            html_template("<button onclick={fn}>Go</button>", {"fn": "run()"})

        # 3. URL template enforces http(s)/root scheme and percent-encodes delimiters
        u = url_template("https://fold.example/orders/{slug}?q={term}",
                         {"slug": "a/b/../c", "term": "pen&admin=1"})
        self.assertEqual(u.url, "https://fold.example/orders/a%2Fb%2F..%2Fc?q=pen%26admin%3D1")
        with self.assertRaises(Diagnostic):
            url_template("javascript:{code}", {"code": "alert(1)"})

        # 4. Handle-relative `RelPath` blocks `..`, backslashes, absolute roots, drive letters, and NUL bytes
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub = root / "config"
            sub.mkdir()
            (sub / "app.toml").write_text("ok = true\n", encoding="utf-8")
            rel = parse_rel_path("config/app.toml")
            resolved = resolve_in_dir_handle(root, rel)
            self.assertEqual(resolved.read_text(encoding="utf-8"), "ok = true\n")

            for attack in ("../secret.txt", "config/../../etc/passwd", "/etc/passwd",
                           "C:/Windows/win.ini", "config\\app.toml", "config/app.toml\x00.txt"):
                with self.assertRaises(Diagnostic):
                    parse_rel_path(attack)


class Milestone34TypedArenasAndLemmasTests(unittest.TestCase):
    def test_typed_arena_proves_handle_validity_and_rejects_cross_arena_handles(self):
        cat = ArenaCatalogue(
            "type TreeNode = {weight: u32, parent: u32} valid true\n"
            "type OtherNode = {code: u32} valid true\n"
        )
        cat.declare_arena("TreeArena", "TreeId", "TreeNode", capacity=4)
        cat.declare_arena("OtherArena", "OtherId", "OtherNode", capacity=4)

        # Build a 2-node parent-linked structure in `TreeArena` and prove `get` handle validity in Z3!
        cat.compile_function(
            "fn build_and_sum(a: &TreeArena, w0: u32, w1: u32) -> r: u64 ! ArenaError\n"
            "  pre a.slots[0].used == 0\n"
            "  changes a.slots[0].used, a.slots[0].weight, a.slots[0].parent, "
            "a.slots[1].weight, a.slots[1].parent, a.slots[2].weight, a.slots[2].parent, "
            "a.slots[3].weight, a.slots[3].parent\n"
            "  post r is ok(total) => total == u64(w0) + u64(w1)\n"
            "{\n"
            "  let root: TreeId = try treearena_alloc(&a, {weight: w0, parent: 0});\n"
            "  let child: TreeId = try treearena_alloc(&a, {weight: w1, parent: u32(root)});\n"
            "  let n0: TreeNode = treearena_get(&read a, root);\n"
            "  let n1: TreeNode = treearena_get(&read a, child);\n"
            "  ok(u64(n0.weight) + u64(n1.weight))\n"
            "}\n"
        )
        state0 = cat.empty_state("TreeArena", {"weight": 0, "parent": 0})
        ans, state1 = cat.run("build_and_sum", {"a": state0, "w0": 120, "w1": 80})
        self.assertEqual(ans, {"ok": 200})
        self.assertEqual(state1["slots"][0]["used"], 2)

        # Cross-arena handle confusion (`OtherId` passed to `treearena_get`) fails statically with TYPE!
        with self.assertRaises(Diagnostic) as ctx_type:
            cat.compile_function(
                "fn wrong_handle(a: &read TreeArena, bad_id: OtherId) -> r: TreeNode\n"
                "  pre u32(bad_id) < a.slots[0].used\n"
                "  post true\n"
                "{\n  treearena_get(&read a, bad_id)\n}\n"
            )
        self.assertEqual(ctx_type.exception.code, "TYPE")

        # Reading an unproved handle without establishing `u32(id) < a.slots[0].used` fails Z3 CALL_PRE!
        with self.assertRaises(Diagnostic) as ctx_bounds:
            cat.compile_function(
                "fn dangling_read(a: &read TreeArena, id: TreeId) -> r: TreeNode\n"
                "  post true\n"
                "{\n  treearena_get(&read a, id)\n}\n"
            )
        self.assertEqual(ctx_bounds.exception.code, "CALL_PRE")

    def test_lemmas_ghost_bindings_and_assert_by_erase_to_zero_wasm_bytes(self):
        pac = ProofAssistCompiler()
        lem_rep = pac.register_lemma(
            "lemma diff_squares_nonneg(a: u32, b: u32)\n"
            "  pre b <= a and a <= 50000\n"
            "  post (a - b) * (a + b) == a * a - b * b\n"
            "{\n"
            "  assert (a - b) * (a + b) == a * a - b * b by {};\n"
            "}\n"
        )
        self.assertEqual(lem_rep["status"], "verified")

        assisted_src = (
            "fn factored_diff(a: u32, b: u32) -> r: u32\n"
            "  pre b <= a and a <= 30000\n"
            "  post r == a * a - b * b\n"
            "{\n"
            "  ghost let gap: u32 = a - b;\n"
            "  assert gap == a - b and (a - b) * (a + b) == a * a - b * b by {\n"
            "    diff_squares_nonneg(a, b);\n"
            "  };\n"
            "  (a - b) * (a + b)\n"
            "}\n"
        )
        compiled = pac.compile_verified_erased(assisted_src)
        self.assertEqual(compiled["status"], "verified")
        self.assertNotIn("ghost", compiled["erased_source"])
        self.assertNotIn("diff_squares_nonneg", compiled["erased_source"])
        self.assertEqual(compiled["image"].run({"a": 100, "b": 40}), 10000 - 1600)

        # Compare emitted Wasm binary against an identical bare function with NO ghost/lemma lines:
        # complete erasure means the compiled code size is identical (modulo function name length)!
        bare_pac = ProofAssistCompiler()
        bare = bare_pac.compile_verified_erased(
            "fn factored_diff(a: u32, b: u32) -> r: u32\n"
            "  pre b <= a and a <= 30000\n"
            "  post r == a * a - b * b\n"
            "{\n"
            "  (a - b) * (a + b)\n"
            "}\n"
        )
        self.assertEqual(compiled["image"].binary, bare["image"].binary)

        # Leaking a ghost variable into runtime code MUST fail with E-GHOST-LEAK!
        with self.assertRaises(Diagnostic) as ctx_leak:
            pac.compile_verified_erased(
                "fn bad_leak(x: u32) -> r: u32\n  post true\n{\n"
                "  ghost let secret_step: u32 = x;\n"
                "  secret_step\n"
                "}\n"
            )
        self.assertEqual(ctx_leak.exception.code, "E-GHOST-LEAK")

        # False `assert ... by` claim MUST fail Z3 verification with E-ASSERT-BY!
        with self.assertRaises(Diagnostic) as ctx_false:
            pac.compile_verified_erased(
                "fn bad_claim(x: u32) -> r: u32\n  post true\n{\n"
                "  assert x == 99 by {};\n"
                "  x\n"
                "}\n"
            )
        self.assertEqual(ctx_false.exception.code, "E-ASSERT-BY")


if __name__ == "__main__":
    unittest.main()

"""Tests for Milestone 57 (2a): multi-size [n, m] arrays, Bytes/Str UTF-8 slices, safe .daj builders, and full C99 parity."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import unittest

from c_emit import audit_c99_source, qualify_c_backend
from domain_library import Catalogue
from fmt import format_source
from one_wasm import Image
from planes import analyze_source_planes
from templates import HtmlFragment, RelPath, SafeUrl, SqlQuery
from testing import check_examples_source
from tree import Diagnostic


HERE = Path(__file__).resolve().parent


class Milestone57MultiSizeArraysTests(unittest.TestCase):
    def test_multi_size_verified_end_to_end_and_scalable_wasm_capacity(self):
        src = """@shared
@guaranteed
fn add_len_bias[b, a](weights: [b]u8, samples: [a]u8) -> r: [b]u32
  pre a <= 1000000
  post all j < b: r[j] == u32(weights[j]) + a
{
  gen[b](\\j -> u32(weights[j]) + len(samples))
}

fn combine_two_streams[n, m](xs: [n]u8, ys: [m]u8) -> r: u64
  pre n <= 100000 and m <= 100000
  post r <= u64(n) * 4294967295 + u64(m) * 4294967295
  example combine_two_streams([10, 20, 30], [4, 5]) == 75
{
  let biased: [m]u32 = add_len_bias(ys, xs);
  let mut buf: [m]u32 = zeros(m);
  for j in 0..m
    inv all k < j: buf[k] == biased[k]
  {
    buf[j] = biased[j];
  }
  let total_x: u64 = sum[n](\\i -> u32(xs[i]));
  let total_y: u64 = sum[m](\\j -> buf[j]);
  let ok_all: bool = all j < m: ys[j] <= 255;
  if ok_all { total_x + total_y } else { 0 }
}
"""
        formatted = format_source(src)
        self.assertIn("fn combine_two_streams[n, m](", formatted)
        self.assertEqual(formatted, format_source(formatted))
        cat = Catalogue.from_module(formatted)
        ex_rep = check_examples_source(formatted, catalogue=cat, wasm=True)
        self.assertEqual(ex_rep["count"], 1)

        cases = [
            {"xs": [], "ys": []},
            {"xs": [10, 20, 30], "ys": [4, 5]},
            {"xs": [1], "ys": [10, 20, 30, 40]},
        ]
        c_rep = qualify_c_backend("", cases, fn_name="combine_two_streams", catalogue=cat)
        self.assertEqual(c_rep["cases_checked"], 3)
        self.assertTrue(c_rep["audit"]["zero_dynamic_malloc"])
        self.assertTrue(c_rep["audit"]["has_static_arena"])

        # Scalable Wasm max_items > 4096 works when requested while default remains 4096!
        default_img = Image(cat, "combine_two_streams")
        with self.assertRaises(Diagnostic) as ctx_lim:
            default_img.run({"xs": [1] * 5000, "ys": [2, 3]})
        self.assertEqual(ctx_lim.exception.code, "LIMIT")

        big_img = Image(cat, "combine_two_streams", max_items=8192)
        ans = big_img.run({"xs": [1] * 5000, "ys": [2, 3]})
        # total_x = 5000, biased = [5002, 5003], total_y = 10005 -> 15005
        self.assertEqual(ans, 15005)

    def test_multi_size_rejects_unused_dimension_or_mismatched_call_dims(self):
        unused_dim_src = """fn bad_dim[n, m](xs: [n]u32) -> r: u32
  post r == n
{
  len(xs)
}
"""
        with self.assertRaises(Diagnostic):
            Catalogue.from_module(unused_dim_src)

        mismatch_call_src = """fn pair_same[k](a: [k]u8, b: [k]u8) -> r: u32
  post r == k
{
  len(a)
}

fn bad_caller[n, m](xs: [n]u8, ys: [m]u8) -> r: u32
  post r == n
{
  pair_same(xs, ys)
}
"""
        with self.assertRaises(Diagnostic):
            Catalogue.from_module(mismatch_call_src)


class Milestone57BytesAndUtf8StrSlicesTests(unittest.TestCase):
    def test_bytes_and_rfc3629_utf8_str_slices_verify_and_enforce_utf8(self):
        src = """@shared
@guaranteed
fn ascii_sanitize_to_str[n](raw: Bytes[n]) -> r: Str[n]
  post all i < n: r[i] < 128
  example ascii_sanitize_to_str(b"hi!") == b"hi!"
{
  gen[n](\\i -> if raw[i] < 128 { raw[i] } else { b"?" })
}

@shared
@guaranteed
fn count_slashes_in_str[n](text: Str[n]) -> r: u32
  post r <= n
  example count_slashes_in_str(b"a/b/c") == 2
{
  let mut hits: u32 = 0;
  for i in 0..n
    inv hits <= i
  {
    if text[i] == b"/" {
      hits = hits + 1;
    }
  }
  hits
}
"""
        formatted = format_source(src)
        self.assertEqual(formatted, format_source(formatted))
        planes_rep = analyze_source_planes(formatted)
        self.assertTrue(all(f["effective_plane"] == "shared" for f in planes_rep["functions"]))

        cat = Catalogue.from_module(formatted)
        ex_rep = check_examples_source(formatted, catalogue=cat, wasm=True)
        self.assertEqual(ex_rep["count"], 2)
        wasm_count = Image(cat, "count_slashes_in_str")

        # Valid multi-byte UTF-8 ("café/€" + 4-byte emoji) passes `Str[n]` precondition!
        valid_utf8 = list("café/€/😀".encode("utf-8"))
        self.assertEqual(wasm_count.run({"text": valid_utf8}), 2)

        # Invalid UTF-8 sequences must be rejected by `Str[n]` contract admission!
        invalid_cases = [
            [0x80],                    # Lone continuation byte
            [0xC0, 0xAF],              # Overlong '/' (CWE-176)
            [0xE0, 0x80, 0xAF],        # 3-byte overlong
            [0xED, 0xA0, 0x80],        # UTF-16 surrogate U+D800
            [0xE2, 0x82],              # Truncated 3-byte sequence at end
            [0xF5, 0x80, 0x80, 0x80],  # Above U+10FFFF
        ]
        for bad_bytes in invalid_cases:
            with self.assertRaises(Diagnostic) as ctx_utf8:
                wasm_count.run({"text": bad_bytes})
            self.assertEqual(ctx_utf8.exception.code, "PRECONDITION")

    def test_returning_invalid_utf8_as_str_fails_z3_postcondition(self):
        bad_utf8_producer = """fn forged_utf8[n](raw: Bytes[n]) -> r: Str[n]
  post len(r) == n
{
  gen[n](\\i -> 255)
}
"""
        with self.assertRaises(Diagnostic) as ctx_bad:
            Catalogue.from_module(bad_utf8_producer)
        self.assertIn(ctx_bad.exception.code, {"POSTCONDITION", "UNKNOWN"})


class Milestone57SafeTemplateBuildersInDajTests(unittest.TestCase):
    def test_sql_html_url_and_path_builders_verify_and_execute_safely(self):
        src = """type OrderId = u64 valid it >= 1

fn build_order_lookup_sql[n](oid: OrderId, customer: Str[n]) -> r: SqlQuery
  post true
{
  sql"SELECT id, status FROM orders WHERE id = {oid} AND customer = {customer}"
}

fn build_badge_html[m](label: Str[m]) -> r: HtmlFragment
  post true
{
  html"<strong>{label}</strong>"
}

fn build_card_html[n, m](cls: Str[n], label: Str[m]) -> r: HtmlFragment
  post true
{
  let badge: HtmlFragment = build_badge_html(label);
  html"<div class={cls}>{badge}</div>"
}

fn build_invoice_url[n](slug: Str[n], page: u32) -> r: SafeUrl
  post true
{
  url"https://example.org/invoices/{slug}?page={page}"
}

fn report_export_path() -> r: RelPath
  post true
{
  path"exports/2026/summary.csv"
}
"""
        formatted = format_source(src)
        self.assertEqual(formatted, format_source(formatted))
        cat = Catalogue.from_module(formatted)

        # 1. SQL parameterisation blocks SQL injection payloads completely!
        inj = list("alice' OR '1'='1".encode("utf-8"))
        q = cat.render_template("build_order_lookup_sql", {"oid": 42, "customer": inj}, wasm=True)
        self.assertIsInstance(q, SqlQuery)
        self.assertEqual(q.statement, "SELECT id, status FROM orders WHERE id = ? AND customer = ?")
        self.assertEqual(q.params, (42, "alice' OR '1'='1"))
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE TABLE orders (id INTEGER, customer TEXT, status TEXT)")
            conn.execute("INSERT INTO orders VALUES (42, 'bob', 'paid'), (99, 'alice', 'draft')")
            self.assertEqual(q.execute(conn), [])
            q_hit = cat.render_template(
                "build_order_lookup_sql",
                {"oid": 42, "customer": list(b"bob")},
                wasm=True,
            )
            self.assertEqual(q_hit.execute(conn), [(42, "paid")])

        # 2. HTML escaping & safe nested HtmlFragment composition!
        xss_cls = list(b'hero" onclick="evil()')
        xss_lbl = list(b"<img src=x onerror=alert(1)>")
        frag = cat.render_template("build_card_html", {"cls": xss_cls, "label": xss_lbl}, wasm=True)
        self.assertIsInstance(frag, HtmlFragment)
        self.assertEqual(
            frag.markup,
            '<div class="hero&quot; onclick=&quot;evil()"><strong>&lt;img src=x onerror=alert(1)&gt;</strong></div>',
        )

        # 3. URL percent-encoding of path and query segments!
        u = cat.render_template(
            "build_invoice_url",
            {"slug": list(b"../../admin?x=1"), "page": 3},
            wasm=True,
        )
        self.assertIsInstance(u, SafeUrl)
        self.assertEqual(u.url, "https://example.org/invoices/..%2F..%2Fadmin%3Fx%3D1?page=3")

        # 4. Validated relative path!
        rp = cat.render_template("report_export_path", {}, wasm=True)
        self.assertIsInstance(rp, RelPath)
        self.assertEqual(rp.posix_rel, "exports/2026/summary.csv")

        # 5. Template functions also compile cleanly to UB-audited ISO C99!
        c_rep = qualify_c_backend("", [{"oid": 7, "customer": list(b"bob")}], fn_name="build_order_lookup_sql", catalogue=cat)
        self.assertEqual(c_rep["cases_checked"], 1)

    def test_compile_time_rejection_of_injection_hazards_and_opaque_forgery(self):
        bad_modules = [
            # CWE-89: quoted SQL hole
            (
                "fn bad[n](s: Str[n]) -> r: SqlQuery\n  post true\n{\n  sql\"SELECT * FROM t WHERE a = '{s}'\"\n}\n",
                "E-SQL-QUOTED-HOLE",
            ),
            # CWE-79: <script> in html"..."
            (
                "fn bad() -> r: HtmlFragment\n  post true\n{\n  html\"<div><script>alert(1)</script></div>\"\n}\n",
                "E-HTML-UNSAFE",
            ),
            # CWE-79: HtmlFragment inside attribute
            (
                "fn bad(inner: HtmlFragment) -> r: HtmlFragment\n  post true\n{\n  html\"<div title={inner}>ok</div>\"\n}\n",
                "E-HTML-CONTEXT",
            ),
            # Bad URL scheme
            (
                "fn bad[n](x: Str[n]) -> r: SafeUrl\n  post true\n{\n  url\"javascript:alert({x})\"\n}\n",
                "E-URL-SCHEME",
            ),
            # CWE-22: path traversal
            (
                "fn bad() -> r: RelPath\n  post true\n{\n  path\"../secrets/key.pem\"\n}\n",
                "E-PATH-ESCAPE",
            ),
            # Forging SqlQuery directly must fail with E-OPAQUE
            (
                "fn forge(x: u32) -> r: SqlQuery\n  post true\n{\n  {template_id: x, hole_count: 0, h0: 0, h1: 0}\n}\n",
                "E-OPAQUE",
            ),
        ]
        for src, expected_code in bad_modules:
            with self.assertRaises(Diagnostic) as ctx_err:
                Catalogue.from_module(src)
            self.assertEqual(ctx_err.exception.code, expected_code)


class Milestone57IsoC99FullParityTests(unittest.TestCase):
    def test_c99_lowers_sized_arrays_perceus_updates_and_atomic_capability_rollback(self):
        # 1. Sized array with Perceus in-place reuse & copy update
        arr_src = """fn bump_and_sum[n](xs: [n]u32) -> r: u64
  pre 1 <= n <= 100000
  post r >= 1
{
  let mut a: [n]u32 = gen[n](\\i -> xs[i]);
  a[0] = sat_add(a[0], 1);
  u64(a[0]) + sum[n](\\i -> a[i])
}
"""
        rep_arr = qualify_c_backend(arr_src, [{"xs": [0]}, {"xs": [10, 20, 30]}])
        self.assertEqual(rep_arr["cases_checked"], 2)
        self.assertIn("daj_arena_alloc(", rep_arr["c_source"])
        self.assertTrue(rep_arr["audit"]["zero_dynamic_malloc"])

        # 2. @atomic capability loan with staged rollback on checked error + &read helper!
        cap_src = """type BalanceErr = insufficient | locked
type VaultRow = {version: u32, locked: bool, balance: u32} valid true
cap Vault model rows: [2]VaultRow
@transactional spec Vault

fn read_slot_balance(v: &read Vault, slot: u32) -> r: u32
  pre slot < 2
  post r == v.rows[slot].balance
{
  v.rows[slot].balance
}

@atomic(v)
fn debit_vault(v: &Vault, slot: u32, amount: u32) -> r: u32 ! BalanceErr
  pre slot < 2 and v.rows[slot].version < 1000000
  changes v.rows[slot].version, v.rows[slot].balance, v.audit
  post r is err(locked) == old(v.rows[slot].locked)
  post r is err(insufficient) == (not old(v.rows[slot].locked) and old(v.rows[slot].balance) < amount)
  post r is ok(rem) => rem == old(v.rows[slot].balance) - amount and v.rows[slot].balance == rem and v.rows[slot].version == old(v.rows[slot].version) + 1
{
  atomic &v {
    if v.rows[slot].locked {
      return err(locked);
    }
    let cur: u32 = read_slot_balance(&read v, slot);
    v.rows[slot].version = v.rows[slot].version + 1;
    if cur < amount {
      err(insufficient)
    } else {
      let next_bal: u32 = cur - amount;
      v.rows[slot].balance = next_bal;
      ok(next_bal)
    }
  }
}
"""
        cat_cap = Catalogue.from_module(cap_src)
        init_vault = {
            "rows": [
                {"version": 1, "locked": False, "balance": 100},
                {"version": 3, "locked": True, "balance": 500},
            ]
        }
        cap_cases = [
            {"v": init_vault, "slot": 0, "amount": 40},   # ok(60), commits version=2, balance=60
            {"v": init_vault, "slot": 0, "amount": 250},  # err(insufficient), rolls back version=2 write!
            {"v": init_vault, "slot": 1, "amount": 10},   # err(locked)
        ]
        rep_cap = qualify_c_backend("", cap_cases, fn_name="debit_vault", catalogue=cat_cap)
        self.assertEqual(rep_cap["cases_checked"], 3)
        self.assertIn("daj_staged_cap", rep_cap["c_source"])
        self.assertIn("*p_v = daj_staged_cap;", rep_cap["c_source"])
        audit_c99_source(rep_cap["c_source"])

        # 3. Milestone 56 Farkas sized-array kernel (`verify_farkas_var_cancel[n]`) now compiles to ISO C99 too!
        farkas_cat = Catalogue.load(HERE / "tcb_kernel" / "farkas_kernel.daj", timeout_ms=10000)
        rep_farkas = qualify_c_backend(
            "",
            [{"weights": [1, 1], "mags": [5, 5], "neg_flags": [0, 1]}],
            fn_name="verify_farkas_var_cancel",
            catalogue=farkas_cat,
        )
        self.assertEqual(rep_farkas["cases_checked"], 1)
        self.assertTrue(rep_farkas["audit"]["zero_dynamic_malloc"])


if __name__ == "__main__":
    unittest.main()

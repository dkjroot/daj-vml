"""Unified One Core proofs and three-engine Wasm checks (Core, Wasmtime, V8)."""

from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import shutil
import subprocess
import unittest

from core_check import validate
from core_ir import Expr
from desk import Programs
from domain_library import Catalogue
from library_io import read
from one_wasm import Image
from test_domain import build
from tree import Diagnostic

HERE = Path(__file__).parent
EXAMPLES = HERE / "examples"
MIN, MAX = -(2**31), 2**31 - 1
REVIEW = dict(decision="candidate", reason="Pure algorithm fixture.", parts="Core check.")


def outcome(fn, inputs):
    try:
        return dict(result=fn(inputs))
    except Diagnostic as fault:
        return dict(error=fault.code)


def run_v8(bundles):
    script = read(HERE / "one_loader.js") + """
const fs = require("fs");
const stringify = v => JSON.stringify(v, (_, x) => typeof x === "bigint" ? x.toString() + "n" : x);
const revive = v => {
  if (typeof v === "string" && /^[0-9]+n$/.test(v)) return BigInt(v.slice(0, -1));
  if (Array.isArray(v)) return v.map(revive);
  if (v && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, revive(x)]));
  return v;
};
(async () => {
  const payload = JSON.parse(fs.readFileSync(0, "utf8"));
  const out = {};
  for (const [name, item] of Object.entries(payload)) {
    const run = await loadOne(new Uint8Array(item.bytes), item.entry || name, item.snapshot);
    out[name] = item.cases.map(raw => {
      try { return {result: run(revive(raw))}; }
      catch (e) { return {error: e.message}; }
    });
  }
  process.stdout.write(stringify(out));
})();
"""
    proc = subprocess.run(["node", "-e", script], input=json.dumps(bundles),
                          capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(proc.stdout)


def encode_u64(value):
    if isinstance(value, list):
        return [encode_u64(x) for x in value]
    if isinstance(value, dict):
        return {k: encode_u64(v) for k, v in value.items()}
    return value


class UnifiedCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        names = ("sort", "lower", "first", "minimum", "maximum", "has")
        sources = {k: (read(EXAMPLES / f"{k}.spec.daj"), read(EXAMPLES / f"{k}.daj")) for k in names}
        cls.pure_in_one = Catalogue("", sources, {k: REVIEW for k in names}, timeout_ms=15000)

    def test_pure_algorithms_verify_directly_in_one_core(self):
        for alt, spec_name in (("selection", "sort"), ("search", "search")):
            spec = read(EXAMPLES / f"{spec_name}.spec.daj")
            body = read(EXAMPLES / f"{alt}.daj")
            cat = Catalogue("", {spec_name: (spec, body)}, {spec_name: REVIEW}, timeout_ms=15000)
            self.assertEqual(cat.records[spec_name]["status"], "verified")
        sort_spec = read(EXAMPLES / "sort.spec.daj")
        sort_body = read(EXAMPLES / "sort.daj")
        for broken in (
            sort_body.replace("inv all k in 1..i: ys[k - 1] <= ys[k]\n", ""),
            sort_body.replace("ys[j - 1] = tmp;", "ys[j - 1] = ys[j];"),
            sort_spec + "\n{\n  xs\n}",
        ):
            with self.assertRaises(Diagnostic):
                Catalogue("", {"sort": (sort_spec, broken)}, {"sort": REVIEW}, timeout_ms=10000)

    def test_surface_discipline_for_unified_control_flow(self):
        spec = "fn f(x: i32) -> r: i32\n post r >= 0"
        cat = build("", (spec, "if x >= 0 { return x; } else { return 0; }"))
        self.assertEqual(cat.run("f", {"x": -9}), 0)
        self.assertEqual(Image(cat, "f").run({"x": -9}), 0)
        for bad, code in (
            ("return 0;\n  1", "UNREACHABLE"),
            ("let mut y: i32 = 0;\n  let z = 1 + if x > 0 { y = 2; 3 } else { 4 };\n  y + z", "TYPE"),
        ):
            with self.assertRaises(Diagnostic) as err:
                build("", (spec, bad))
            self.assertEqual(err.exception.code, code)
        opt_spec = "fn g(x: ?u32) -> r: bool\n post r == not (x is none)"
        with self.assertRaisesRegex(Diagnostic, "shadowed"):
            build("", (opt_spec, "x is some(x)"))

    @unittest.skipUnless(shutil.which("node"), "Node V8 unavailable")
    def test_pure_and_mixed_three_engine_differential(self):
        bundles = {}
        expected_all = {}
        for name in ("sort", "lower", "first", "minimum", "maximum", "has"):
            image = Image(self.pure_in_one, name)
            cases = []
            for n in range(4):
                for raw in product((MIN, 0, MAX), repeat=n):
                    xs = list(raw)
                    if name in {"sort", "minimum", "maximum"}:
                        cases.append({"values" if name == "maximum" else "xs": xs})
                    else:
                        for key in (MIN, 0, 1, MAX):
                            cases.append(dict(xs=xs if name == "has" else sorted(xs), key=key))
            if name in {"first", "lower"}:
                cases.append(dict(xs=[2, 1], key=1))
            want = []
            for case in cases:
                before = json.loads(json.dumps(case))
                core_out = outcome(lambda d, k=name: self.pure_in_one.run(k, d), case)
                wasm_out = outcome(image.run, case)
                self.assertEqual(case, before)
                self.assertEqual(wasm_out, core_out)
                want.append(core_out)
            bundles[name] = dict(bytes=list(image.binary), snapshot=self.pure_in_one.snapshot, cases=cases)
            expected_all[name] = want

        prices = Catalogue.load(EXAMPLES / "orders/linked.toml", pure=Programs().library.pure)
        fp_img = Image(prices, "first_price")
        fp_cases = [
            dict(keys=[3, 7, 7], lines=[dict(quantity=1, unit=100, discount=0),
                                        dict(quantity=1, unit=199, discount=0),
                                        dict(quantity=1, unit=250, discount=0)], key=7),
            dict(keys=[3, 7], lines=[dict(quantity=1, unit=100, discount=0),
                                     dict(quantity=1, unit=199, discount=0)], key=5),
            dict(keys=[7, 3], lines=[dict(quantity=1, unit=100, discount=0),
                                     dict(quantity=1, unit=199, discount=0)], key=3),
        ]
        fp_want = [outcome(lambda d: prices.run("first_price", d), c) for c in fp_cases]
        self.assertEqual([outcome(fp_img.run, c) for c in fp_cases], fp_want)
        bundles["first_price"] = dict(bytes=list(fp_img.binary), snapshot=prices.snapshot, cases=fp_cases)
        expected_all["first_price"] = fp_want

        v8_out = run_v8(bundles)
        self.assertEqual(v8_out, expected_all)

    @unittest.skipUnless(shutil.which("node"), "Node V8 unavailable")
    def test_options_records_updates_and_runtime_traps(self):
        types = """
type Pair = {lo: u32, hi: u32} valid lo <= hi
type Fault = bad
"""
        slide_spec = "fn slide(p: Pair, next: u32) -> r: Pair ! Invalid[Pair]\n post r is ok(q) => q.lo == p.hi and q.hi == next\n post r is err(invalid) => p.hi > next"
        slide_body = "valid[Pair]({p with lo: p.hi, hi: next})"
        opt_spec = "fn box_u64(flag: bool, inner: bool, x: u64) -> r: ??u64\n post not flag => r is none"
        opt_body = "if not flag { none } else { if inner { some(some(x)) } else { some(none) } }"
        match_spec = """fn step(p: Pair, delta: u32) -> r: u32
 post p.hi <= delta => r == delta
 post p.hi > delta => r == p.lo"""
        match_body = """let mut out = p.lo;
  match valid[Pair]({p with lo: p.hi, hi: delta}) {
    ok(q) => { out = q.hi; out },
    err(invalid) => out,
  }"""
        cat = build(types, (slide_spec, slide_body), (opt_spec, opt_body), (match_spec, match_body))
        for name, cases, js_cases in (
            ("slide",
             [dict(p=dict(lo=2, hi=5), next=9), dict(p=dict(lo=2, hi=5), next=4)],
             None),
            ("box_u64",
             [dict(flag=False, inner=False, x=0),
              dict(flag=True, inner=False, x=0),
              dict(flag=True, inner=True, x=0),
              dict(flag=True, inner=True, x=2**64 - 1)],
             [dict(flag=False, inner=False, x="0n"),
              dict(flag=True, inner=False, x="0n"),
              dict(flag=True, inner=True, x="0n"),
              dict(flag=True, inner=True, x=f"{2**64 - 1}n")]),
            ("step",
             [dict(p=dict(lo=1, hi=4), delta=8), dict(p=dict(lo=1, hi=6), delta=3)],
             None),
        ):
            img = Image(cat, name)
            want = []
            for c in cases:
                ans = cat.run(name, c)
                self.assertEqual(img.run(c), ans)
                want.append(dict(result=ans))
            raw_v8 = run_v8({name: dict(bytes=list(img.binary), snapshot=cat.snapshot,
                                        cases=js_cases or cases)})[name]
            if name == "box_u64":
                def to_v8(v):
                    if isinstance(v, int):
                        return f"{v}n"
                    if isinstance(v, dict):
                        return {k: to_v8(x) for k, x in v.items()}
                    return v
                want = [to_v8(x) for x in want]
            self.assertEqual(raw_v8, want)

    @unittest.skipUnless(shutil.which("node"), "Node V8 unavailable")
    def test_order_desk_single_wasm_abi_in_v8(self):
        code = Programs()
        self.assertEqual(code.lookup.run(dict(xs=[105, 207, 314], key=207)), {"some": 1})
        self.assertIsNone(code.lookup.run(dict(xs=[105, 207, 314], key=999)))
        with self.assertRaisesRegex(Diagnostic, "PRECONDITION"):
            code.lookup.run(dict(xs=[207, 105], key=105))
        sample = dict(gross=[597, 650], net=[507, 650])
        self.assertEqual(code.savings.run(sample), [90, 0])
        v8 = run_v8({"savings": dict(bytes=list(code.savings.binary),
                                     snapshot=code.library.snapshot,
                                     cases=[sample, dict(gross=[], net=[])])})["savings"]
        self.assertEqual(v8, [dict(result=[90, 0]), dict(result=[])])

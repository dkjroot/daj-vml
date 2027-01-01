"""The test harness may use Python. The distribution and all child commands must not."""

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from bootstrap_native import build, COMMAND, WINDOWS
from canonical_wasm import CanonicalWasmCompiler, compile_canonical_wasm_from_file
from domain_library import Catalogue
from selfhost_bootstrap import SELFHOST_COMPILER_DIR

EXAMPLES = Path(__file__).with_name("examples")


class NativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.kit = cls.root / "DAJ tools"
        build(cls.kit)
        cls.cli = cls.kit / COMMAND

    def setUp(self):
        tmp = TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.src = self.cwd / "main.daj"
        self.app = self.cwd / ("example.exe" if WINDOWS else "example")
        self.wasm = self.cwd / "result.wasm"

    def execute(self, exe, *args, error=None):
        env = {k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ}
        env["PATH"] = str(exe.parent)
        self.assertIsNone(shutil.which("python", path=env["PATH"]))
        result = subprocess.run([exe, *args], env=env, cwd=self.cwd, capture_output=True, text=True)
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def source(self, text):
        self.src.write_text(text, encoding="utf-8", newline="\n")

    def compile(self, entry, **kw):
        return self.execute(self.cli, "compile", self.src, "--entry", entry, "--out", self.wasm, **kw)

    def program(self, entry, **kw):
        return self.execute(self.cli, "build", self.src, "--entry", entry, "--exe", self.app, **kw)

    def test_rebuild_then_build_with_new_seed(self):
        self.assertFalse(any("python" in p.name.lower() or p.suffix == ".py" for p in self.kit.iterdir()))
        kit = self.cwd / "second generation"
        shutil.copytree(self.kit, kit, ignore=shutil.ignore_patterns("stage2.wasm"))
        src = self.cwd / "src"
        shutil.copytree(SELFHOST_COMPILER_DIR, src)
        self.execute(self.cli, "bootstrap", src / "sh_vc_smt.daj", "--out", kit / "stage2.wasm")
        self.assertEqual((kit / "stage2.wasm").read_bytes(), (self.kit / "stage2.wasm").read_bytes())
        shutil.rmtree(src)
        self.source((EXAMPLES / "is_even.daj").read_text())
        self.execute(kit / COMMAND, "build", self.src, "--entry", "is_even", "--exe", self.app)
        self.src.unlink()
        shutil.rmtree(kit)
        self.copy_runtime()
        self.assertEqual(self.execute(self.app, "24").stdout, "true\n")
        self.assertEqual(self.execute(self.app, "25").stdout, "false\n")
        self.execute(self.app, "4294967296", error="out-of-range")
        self.execute(self.app, error="expected 1 arguments")

    def copy_runtime(self):
        pattern = "*wasmtime*.dll" if WINDOWS else "*wasmtime*.so*"
        for lib in self.kit.glob(pattern):
            shutil.copy2(lib, self.cwd)

    def test_run_without_writing_a_program(self):
        self.source((EXAMPLES / "step.daj").read_text())
        args = ("run", self.src, "--entry", "step")
        self.assertEqual(self.execute(self.cli, *args, "12").stdout, "13\n")
        self.execute(self.cli, *args, "100", error="entry precondition failed")
        self.execute(self.cli, *args, error="expected 1 arguments")
        self.source(self.src.read_text().replace("= x + 1;", "= x + 2;"))
        self.execute(self.cli, *args, "12", error="POST proof query")
        self.assertEqual(list(self.cwd.iterdir()), [self.src])

    def test_scalar_boundaries(self):
        self.copy_runtime()
        for ty, arg, bad in [("u8", "255", "256"), ("u64", str(2**64-1), "-1"),
                             ("i32", "-2147483648", "2147483648"), ("bool", "false", "3")]:
            with self.subTest(ty=ty):
                self.source(f"fn ident(x: {ty}) -> r: {ty}\n  post r == x\n{{\n  x\n}}\n")
                self.program("ident")
                self.assertEqual(self.execute(self.app, arg).stdout.strip(), arg)
                self.execute(self.app, bad, error="expected" if ty == "bool" else "out-of-range")
                self.app.unlink()

    def test_proofs_and_frontend_fail_closed(self):
        step = (EXAMPLES / "step.daj").read_text()
        self.source(step)
        self.assertEqual(self.execute(self.cli, "fmt", self.src).stdout, step)
        self.assertEqual(self.execute(self.cli, "smt", self.src).stdout.count("(check-sat)"), 2)
        self.execute(self.cli, "check", self.src)
        self.copy_runtime()
        self.program("step")
        self.assertEqual(self.execute(self.app, "99").stdout, "100\n")
        self.execute(self.app, "100", error="entry precondition failed")
        self.execute(self.app, "4294967295", error="entry precondition failed")
        self.app.unlink()
        self.source(step.replace("= x + 1;", "= x + 2;"))
        self.execute(self.cli, "check", self.src, error="proof query")
        self.program("step", error="proof query")
        self.source(step.replace("  pre x < 100\n", ""))
        self.program("step", error="proof query")
        self.source(step.replace("let y:", "let mut y:"))
        self.program("step")
        self.assertEqual(self.execute(self.app, "99").stdout, "100\n")
        self.app.unlink()
        self.source(step.replace("  y\n", "  absent\n"))
        self.compile("step", error="unknown_ident")
        self.assertFalse(self.app.exists())
        self.assertFalse(self.wasm.exists())

    def test_proved_multi_module_program_and_source_diagnostics(self):
        self.copy_runtime()
        step = (EXAMPLES / "step.daj").read_text()
        advance = (EXAMPLES / "advance.daj").read_text()
        helper = self.cwd / "step.daj"
        helper.write_text(step, newline="\n")
        self.source(advance)
        # Run the same example through the independent reference verifier and emitter.
        cat = Catalogue.load(self.src)
        expected = compile_canonical_wasm_from_file(self.src, "advance", catalogue=cat)
        self.compile("advance")
        self.assertEqual(self.wasm.read_bytes(), expected.binary)
        self.program("advance")
        for x in [0, 1, 98, 99, 100, 101, 2**32-1]:
            self.assertEqual(self.execute(self.app, str(x)).stdout.strip(), str(x + 2 if x < 99 else x))
        self.app.unlink()
        self.source(advance.replace("if x < 99", "if x <= 99"))
        self.program("advance", error="main.daj:7: CALL_PRE")
        self.source(advance)
        helper.write_text(step.replace("= x + 1;", "= x + 2;"), newline="\n")
        self.program("advance", error="step.daj:3: POST")
        self.assertFalse(self.app.exists())

    def test_entry_predicate_is_proved_for_all_inputs(self):
        self.copy_runtime()
        source = ("fn ratio(x: u32, y: u32) -> r: u32\n"
                  "  pre y > 0  # division guard\n  pre x / y < 10\n"
                  "  post r == x / y\n{\n  x / y\n}\n")
        self.source(source)
        self.program("ratio")
        self.assertEqual(self.execute(self.app, "18", "2").stdout, "9\n")
        self.execute(self.app, "18", "0", error="entry precondition failed")
        self.execute(self.app, "20", "2", error="entry precondition failed")
        self.app.unlink()
        # This contract is mathematical, but its executable test would overflow.
        self.source("fn ident(x: u32) -> r: u32\n  pre x + 1 > x\n  post r == x\n{\n  x\n}\n")
        self.execute(self.cli, "check", self.src)
        self.program("ident", error="generated entry predicate")
        self.assertFalse(self.app.exists())

    def test_checked_integer_conversions_and_mixed_widths(self):
        self.copy_runtime()
        source = ("fn mixed(x: u32, y: u8) -> r: u32\n  pre x < 100\n"
                  "  post r == x + u32(y)\n{\n  x + u32(y)\n}\n")
        self.source(source)
        self.program("mixed")
        self.assertEqual(self.execute(self.app, "99", "255").stdout, "354\n")
        self.execute(self.app, "100", "1", error="entry precondition")
        self.app.unlink()
        self.source("fn narrow(x: u32) -> r: u8\n  post true\n{\n  u8(x)\n}\n")
        self.program("narrow", error="OVERFLOW")
        self.assertFalse(self.app.exists())
        # A narrow intermediate must be checked at its own width.
        self.source("fn wide(y: u8) -> r: u32\n  post true\n{\n  u32(y + 1)\n}\n")
        self.program("wide", error="OVERFLOW")
        self.assertFalse(self.app.exists())

    def test_imports_and_binary_parity(self):
        dep = "fn ident(x: u32) -> r: u32\n  post r == x\n{\n  x\n}\n"
        (self.cwd / "lib").mkdir()
        depfile = self.cwd / "lib" / "helper.daj"
        depfile.write_text(dep, newline="\n")
        main = "# use missing;\nuse lib::helper;\nfn go(x: u32) -> r: u32\n  post true\n{\n  ident(x)\n}\n"
        self.source(main)
        self.compile("go")
        want = CanonicalWasmCompiler([dep, main]).compile_module("go")
        self.assertEqual(self.wasm.read_bytes(), want)
        self.compile("go", error="fresh output")
        self.assertEqual(self.wasm.read_bytes(), want)
        depfile.write_text("use main;\n" + dep, newline="\n")
        self.compile("go", error="cyclic import")

    def verified_example(self, name, entry, samples):
        source = (EXAMPLES / (name + ".daj")).read_text(encoding="utf-8")
        self.source(source)
        cat = Catalogue.load(self.src)
        expected = compile_canonical_wasm_from_file(self.src, entry, catalogue=cat)
        self.compile(entry)
        self.assertEqual(self.wasm.read_bytes(), expected.binary)
        self.wasm.unlink()
        self.copy_runtime()
        self.program(entry)
        for args, want in samples:
            self.assertEqual(self.execute(self.app, *map(str, args)).stdout.strip(), str(want))
        self.app.unlink()
        return source

    def reject(self, source, entry, error):
        self.source(source)
        self.program(entry, error=error)
        self.assertFalse(self.app.exists())

    def test_loop_induction_and_early_returns(self):
        source = self.verified_example("capped", "capped", [
            ((0,), 0), ((1,), 1), ((10,), 10), ((11,), 10), ((2**32 - 1,), 10)])
        for old, new, error in [
            ("i <= n and", "i < n and", "ENTRY"),
            ("i <= 10", "i < 10", "PRESERVATION"),
            ("measure n - i", "measure i - n", "MEASURE"),
            ("i = i + 1;", "i = i;", "DESCENT"),
            ("return i;", "return 1;", "POST"),
            ("i = i + 1;", "i = i + n;", "OVERFLOW"),
        ]:
            with self.subTest(error=error):
                self.reject(source.replace(old, new), "capped", error + " proof query")
        # No fixed clause count. Clause 34 must still be type checked.
        many = source.replace("    measure", "    inv i <= n\n" * 32 + "    measure")
        self.source(many)
        self.execute(self.cli, "check", self.src)
        self.reject(many.replace("    measure", "    inv missing == 0\n    measure"),
                    "capped", "unknown_ident")

    def test_nested_loops_and_branch_local_writes(self):
        nested = """fn double_count(n: u32) -> r: u32
  pre n <= 1000
  post r == n + n
{
  let mut i: u32 = 0;
  let mut total: u32 = 0;
  while i < n
    inv i <= n
    inv total == i * 2
    measure n - i
  {
    let mut j: u32 = 0;
    while j < 2
      inv j <= 2
      inv total == i * 2 + j
      measure 2 - j
    {
      total = total + 1;
      j = j + 1;
    }
    i = i + 1;
  }
  total
}
"""
        self.source(nested)
        Catalogue.load(self.src)
        self.assertEqual(self.execute(self.cli, "run", self.src, "--entry", "double_count", "74").stdout, "148\n")
        self.reject(nested.replace("total = total + 1;", "total = total + 2;"),
                    "double_count", "PRESERVATION")
        branch = """fn choose(x: u32) -> r: u32
  post r == x
{
  if x == 0 { return 0; }
  let mut y: u32 = x - 1;
  if x < 10 {
    y = y + 1;
  } else {
    y = x;
  }
  y
}
"""
        self.source(branch)
        for x in [0, 2, 11, 2**32-1]:
            self.assertEqual(self.execute(self.cli, "run", self.src, "--entry", "choose", str(x)).stdout.strip(), str(x))
        self.reject(branch.replace("y = x;", "y = 1;"), "choose", "POST")
        self.reject(branch.replace("return 0;", "return x - 1;"), "choose", "OVERFLOW")

    def test_returning_branches_and_fallthrough(self):
        both = """fn both(x: bool) -> r: bool
  post r == x
{
  if x { return true; } else { return false; }
}
"""
        one = """fn one(x: u32) -> r: u32
  post r == x
{
  if x > 1 { return x; } else { x }
}
"""
        for source, entry, inputs in [(both, "both", ("true", "false")), (one, "one", ("0", "7"))]:
            self.source(source)
            Catalogue.load(self.src)
            for x in inputs:
                self.assertEqual(self.execute(self.cli, "run", self.src, "--entry", entry, x).stdout.strip(), x)
        self.reject(both.replace("return true;", "return false;"), "both", "POST")
        self.reject(one.replace("return x;", "return 1;"), "one", "POST")
        self.reject("""fn unbound(x: u32) -> r: u32
  post true
{
  if x == 0 { return 0; }
}
""", "unbound", "RETURN")

    def test_recursive_components(self):
        source = self.verified_example("parity", "ping", [
            ((0,), "true"), ((1,), "false"), ((99,), "false"), ((100,), "true")])
        self.reject(source.replace("pong(n - 1)", "pong(n)"), "ping", "DESCENT")
        self.reject(source.replace("  measure n\n", "", 1), "ping", "unsupported_vc")
        down = """@host
fn countdown(n: u32) -> r: u32
  measure n
  post r == 0
{
  if n == 0 { return 0; }
  countdown(n - 1)
}
"""
        self.source(down)
        Catalogue.load(self.src)
        self.assertEqual(self.execute(self.cli, "run", self.src, "--entry", "countdown", "73").stdout, "0\n")
        self.reject(down.replace("countdown(n - 1)", "countdown(n)"), "countdown", "DESCENT")
        self.reject(down.replace("measure n", "measure 100 - n"), "countdown", "MEASURE")

    def test_array_bounds_and_value_semantics(self):
        source = self.verified_example("fill", "fill", [((0,), 0), ((2**32 - 1,), 2**32-1)])
        self.reject(source.replace("xs[i] = x;", "xs[i + 1] = x;"), "fill", "BOUNDS")
        self.reject(source.replace("xs[i] = x;", "xs[i] = 0;"), "fill", "PRESERVATION")
        reader = """fn read_at(xs: [8]u32, i: u32) -> r: u32
  pre i < 8
  post r == xs[i]
{
  xs[i]
}
fn set_at(i: u32, x: u32) -> r: u32
  pre i < 8
  post r == x
{
  let mut xs: [8]u32 = zeros(8);
  xs[i] = x;
  read_at(xs, i)
}
"""
        self.source(reader)
        Catalogue.load(self.src)
        self.assertEqual(self.execute(self.cli, "run", self.src, "--entry", "set_at", "7", "37").stdout, "37\n")
        self.reject(reader.replace("i < 8", "i <= 8"), "set_at", "BOUNDS")
        # Like the reference frontend, zeros requires an integer element.
        self.reject("""fn marks(x: bool) -> r: bool
  post r == x
{
  let mut xs: [4]bool = zeros(4);
  xs[1] = x;
  xs[1]
}
""", "marks", "type_mismatch")
        # A let snapshot of a mutable array must not alias later writes.
        snapshot = """fn alias(x: u32) -> r: u32
  post r == 0
{
  let mut xs: [2]u32 = zeros(2);
  let snapshot: [2]u32 = xs;
  xs[0] = x;
  snapshot[0]
}
"""
        for ty in ["u8", "u32"]:
            self.source(snapshot.replace("u32", ty))
            cat = Catalogue.load(self.src)
            expected = compile_canonical_wasm_from_file(self.src, "alias", catalogue=cat)
            self.compile("alias")
            self.assertEqual(self.wasm.read_bytes(), expected.binary)
            self.wasm.unlink()
            self.program("alias")
            self.assertEqual(self.execute(self.app, "33").stdout, "0\n")
            self.app.unlink()

    def test_record_validity_and_updates(self):
        source = self.verified_example("distance", "distance", [
            ((8, 2), 6), ((2, 8), 6), ((42, 42), 0), ((0, 2**32-1), 2**32-1)])
        self.reject(source.replace("lo: y, hi: x", "lo: x, hi: y"), "distance", "VALID")
        self.reject(source.replace("valid lo <= hi", "valid true"), "distance", "OVERFLOW")
        self.reject(source.replace("valid lo <= hi", "valid lo / hi == 0"), "distance", "DIV_ZERO")
        update = """type Interval = {lo: u32, hi: u32} valid lo <= hi
fn update(x: u32) -> r: u32
  post r == x
{
  let p: Interval = {lo: 0, hi: x};
  let q: Interval = {p with lo: x};
  q.lo
}
"""
        self.source(update)
        self.assertEqual(self.execute(self.cli, "run", self.src, "--entry", "update", "46").stdout, "46\n")
        self.reject(update.replace("with lo: x", "with lo: 100"), "update", "VALID")

    def test_nested_domains_and_snapshots(self):
        source = self.verified_example("snapshot", "snapshot", [
            ((0,), 0), ((57,), 57), ((2**32 - 1,), 2**32 - 1)])
        for old, new, error in [
            ("pos: 3", "pos: 8", "VALID"),
            ("pos < limit", "false", "VALID"),
            ("limit: 8", "limit: 9", "VALID"),
            ("pos < limit", "pos <= limit", "BOUNDS"),
            ("pos: 3, limit: 8", "pos: 3, pos: 3", "type_mismatch"),
            ("xs[3] = x", "xs[4] = x", "POST"),
        ]:
            with self.subTest(new=new):
                self.reject(source.replace(old, new), "snapshot", error)

    def test_record_predicate_must_be_defined_before_it_can_be_assumed(self):
        source = (EXAMPLES / "snapshot.daj").read_text()
        guard = "cursor.limit <= 8"
        # Cursor.pos is unsigned, so pos < limit also rules out limit == 0.
        valid = source.replace(guard, guard + " and 12 / cursor.limit <= 12 and data[cursor.pos] >= 0")
        self.source(valid)
        Catalogue.load(self.src)
        self.execute(self.cli, "check", self.src)
        self.reject(valid.replace("pos < limit", "pos <= limit"), "snapshot", "DIV_ZERO")
        self.reject(source.replace(guard, "data[cursor.pos] >= 0 and " + guard), "snapshot", "BOUNDS")
        self.reject(source.replace(guard, guard + " and data[cursor.pos] == 0"), "snapshot", "VALID")
        self.reject(source.replace(guard, "cursor.limit"), "snapshot", "type_mismatch")

    def test_record_result_and_packed_array_replacement(self):
        source = """type Key = {pos: u32, active: bool} valid active and pos < 4
type Box = {data: [4]u8, key: Key} valid data[key.pos] <= 255
fn renew(box: Box, xs: [4]u8) -> r: Box
  post r.key.pos == box.key.pos
  post r.key.active
  post r.data[box.key.pos] == xs[box.key.pos]
{
  {box with data: xs}
}
fn get(x: u8) -> r: u8
  post r == x
{
  let mut xs: [4]u8 = zeros(4);
  let key: Key = {active: true, pos: 3};
  let box: Box = {key: key, data: xs};
  xs[3] = x;
  let saved: Box = renew(box, xs);
  xs[3] = 0;
  saved.data[saved.key.pos]
}
"""
        self.source(source)
        cat = Catalogue.load(self.src)
        expected = compile_canonical_wasm_from_file(self.src, "get", catalogue=cat)
        self.compile("get")
        self.assertEqual(self.wasm.read_bytes(), expected.binary)
        self.copy_runtime()
        self.program("get")
        self.assertEqual(self.execute(self.app, "255").stdout, "255\n")
        self.app.unlink()
        self.reject(source.replace("active: true", "active: false"), "get", "VALID")
        self.reject(source.replace("{box with data: xs}", "box"), "get", "POST")
        self.reject(source.replace("post r.key.active", "post not r.key.active"), "get", "POST")

    def test_nested_record_at_loop_head(self):
        source = """type Count = {n: u32} valid n <= 4
type Wrap = {c: Count} valid true
fn next(x: u32) -> r: u32
  pre x <= 4
  post r == x
{
  let c: Count = {n: 0};
  let mut w: Wrap = {c: c};
  while w.c.n < x
    inv w.c.n <= x
    measure x - w.c.n
  {
    let t: Count = {n: w.c.n + 1};
    w = {w with c: t};
  }
  w.c.n
}
"""
        self.source(source)
        Catalogue.load(self.src)
        self.assertEqual(self.execute(self.cli, "run", self.src, "--entry", "next", "4").stdout, "4\n")
        self.reject(source.replace("n: w.c.n + 1", "n: w.c.n"), "next", "DESCENT")

    def test_array_snapshot_survives_a_loop_back_edge(self):
        # The only write is textually BEFORE the capture. The next
        # iteration must not change the data saved by the first one.
        source = """type Buffer = {data: [2]u32} valid true
fn keep(x: u32) -> r: u32
  post r == x
{
  let mut xs: [2]u32 = zeros(2);
  let mut b: Buffer = {data: xs};
  let mut i: u32 = 0;
  while i < 2
    inv i <= 2
    inv i > 0 => b.data[0] == x
    measure 2 - i
  {
    xs[0] = if i == 0 { x } else { 0 };
    if i == 0 { b = {data: xs}; }
    i = i + 1;
  }
  b.data[0]
}
"""
        self.source(source)
        cat = Catalogue.load(self.src)
        expected = compile_canonical_wasm_from_file(self.src, "keep", catalogue=cat)
        self.compile("keep")
        self.assertEqual(self.wasm.read_bytes(), expected.binary)
        self.assertEqual(self.execute(self.cli, "run", self.src, "--entry", "keep", "120").stdout, "120\n")

    def test_deep_record_proof_grows_workspace(self):
        # Cross the seed's declaration count. Literal validity clauses
        # must not allocate a full parser and proof workspace per record.
        depth = 300
        records = ["type Tier0 = {x: u32} valid true"]
        body = ["  let a0: Tier0 = {x: x};"]
        for i in range(1, depth + 1):
            records.append(f"type Tier{i} = {{child: Tier{i-1}}} valid true")
            body.append(f"  let a{i}: Tier{i} = {{child: a{i-1}}};")
        source = "\n".join([*records, "fn deep(x: u32) -> r: u32", "  post r == x", "{",
                            *body, f"  a{depth}" + ".child" * depth + ".x", "}", ""])
        self.source(source)
        run = self.execute(self.cli, "run", self.src, "--entry", "deep", "37")
        self.assertIn("storage x2", run.stderr)
        self.assertEqual(run.stdout, "37\n")
        self.reject(source.replace("post r == x", "post r != x"), "deep", "POST")

    def test_workspace_growth_and_wide_signature(self):
        params = ", ".join(f"x{i}: u32" for i in range(140))
        source = "# " + "x"*530000 + f"\nfn wide({params}) -> r: u32\n  post true\n{{\n  x139\n}}\n"
        self.source(source)
        self.assertIn("storage x2", self.compile("wide").stderr)
        self.assertEqual(self.wasm.read_bytes(), CanonicalWasmCompiler([source]).compile_module("wide"))
        self.wasm.unlink()
        functions = ["fn add0(x: u32) -> r: u32\n  post true\n{\n  x\n}\n"]
        for i in range(1, 300):
            functions.append(f"fn add{i}(x: u32) -> r: u32\n  post true\n{{\n  add{i-1}(x) + 1\n}}\n")
        source = "".join(functions)
        self.source(source)
        self.assertIn("storage x2", self.compile("add299").stderr)
        self.assertEqual(self.wasm.read_bytes(), CanonicalWasmCompiler([source]).compile_module("add299"))

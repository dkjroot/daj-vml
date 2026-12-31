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
        self.program("step", error="unsupported_vc")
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

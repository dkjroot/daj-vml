"""The test harness may use Python. The distribution and all child commands must not."""

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from bootstrap_native import build, COMMAND, WINDOWS
from canonical_wasm import CanonicalWasmCompiler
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
        self.program("step", error="unsupported_vc")  # cannot enforce a precondition at entry
        self.source(step.replace("= x + 1;", "= x + 2;"))
        self.execute(self.cli, "check", self.src, error="proof query")
        self.program("step", error="proof query")
        self.source(step.replace("  pre x < 100\n", ""))
        self.program("step", error="proof query")
        self.source(step.replace("  y\n", "  if x == 1 { y } else { y }\n"))
        self.program("step", error="unsupported_vc")
        self.source(step.replace("  y\n", "  absent\n"))
        self.compile("step", error="unknown_ident")
        self.assertFalse(self.app.exists())
        self.assertFalse(self.wasm.exists())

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

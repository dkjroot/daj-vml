"""End-to-end checks through the Stage 2 Wasm toolchain and package host."""

from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import wasmtime
import z3

from canonical_wasm import CanonicalWasmCompiler
from cert_checker import CertError, LinExpr
from certificates import generate_certificate
import daj
from selfhost_bootstrap import compile_project_with_stage2, load_selfhost_compiler_bundle, run_compiler_arena
from selfhost_proofs import emit_smt, encode_witness, replay_certificate
from tree import Diagnostic
from wasm_cap_host import HostCapabilityError, package_daj_wasm, run_daj_package

EXAMPLES = Path(__file__).parent / "examples"
STEP = (EXAMPLES / "step.daj").read_text(encoding="utf-8")
ECHO = (EXAMPLES / "echo.daj").read_text(encoding="utf-8")


class ToolchainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = load_selfhost_compiler_bundle()

    def run_tool(self, data, entry="", mode=0):
        return run_compiler_arena(self.bundle.stage2_image.arena, self.bundle.catalogue,
                                  data, entry, mode=mode)

    def test_desugaring_parity(self):
        for src, entry in [
            (ECHO, "echo"),
            ("buf Bytes[8] of u8\n", "bytes_push"),
            ("buf Bytes[8] of u8\n", "bytes_hash"),
            ("buf Items[4] of u32\n", "items_set"),
            ("refine Price = u32 valid it <= 100\n"
             "opaque type Meter = {cost: Price} valid true\n"
             "fn cost(m: Meter) -> r: Price\n  post r == m.cost\n{\n  m.cost\n}\n", "cost"),
        ]:
            with self.subTest(entry=entry):
                result = self.run_tool(src, entry)
                self.assertTrue(result["ok"], result.get("error"))
                self.assertEqual(result["wasm_bytes"], CanonicalWasmCompiler([src]).compile_module(entry))
        self.assertEqual(self.run_tool(STEP, mode=1)["wasm_bytes"].decode(), STEP)
        self.assertFalse(self.run_tool(STEP, mode=4)["ok"])

    def test_smt_for_valid_and_broken_functions(self):
        def answers(source):
            ctx = z3.Context()
            return z3.z3core.Z3_eval_smtlib2_string(ctx.ref(), emit_smt(source)).split()
        self.assertEqual(answers(STEP), ["unsat", "unsat"])
        self.assertEqual(answers(STEP.replace("= x + 1;", "= x + 2;")), ["unsat", "sat"])
        self.assertEqual(answers(STEP.replace("  pre x < 100\n", "")), ["sat", "unsat"])
        self.assertEqual(answers(STEP.replace("x + 1;", "x / x;"))[0], "sat")
        self.assertEqual(answers(STEP + STEP.replace("step", "again")), ["unsat"] * 4)
        self.assertEqual(answers("fn invert(x: bool) -> r: bool\n  post r != x\n{\n  not x\n}\n"), ["unsat"])
        self.assertEqual(answers(STEP.replace("  y\n", "  if x == 0 { y } else { y }\n")), ["unsat"] * 2)
        with self.assertRaisesRegex(Diagnostic, "unsupported_vc"):
            emit_smt(STEP.replace("let y:", "let mut y:"))

    def test_guarded_calls_and_short_circuit_proofs(self):
        def answers(source):
            ctx = z3.Context()
            return z3.z3core.Z3_eval_smtlib2_string(ctx.ref(), emit_smt(source)).split()

        wrapper = (EXAMPLES / "advance.daj").read_text().replace("use step;\n", "")
        for source in (STEP + wrapper, wrapper + STEP):
            self.assertEqual(answers(source), ["unsat"] * 6)
            self.assertIn("sat", answers(source.replace("if x < 99", "if x <= 99")))
            self.assertIn("sat", answers(source.replace("= x + 1;", "= x + 2;")))
        # Two calls must get distinct results, even with the same callee.
        pair = ("fn pair(x: u32) -> r: u32\n  pre x < 99\n  post r == x + 2\n"
                "{\n  step(step(x))\n}\n")
        self.assertEqual(answers(STEP + pair), ["unsat"] * 5)
        self.assertIn("sat", answers(STEP + pair.replace("x < 99", "x < 100")))
        # A caller may only rely on the declared contract, never the implementation.
        self.assertIn("sat", answers(STEP.replace("post r == x + 1", "post true") + pair))
        div = ("fn safe(x: u32) -> r: bool\n  post r\n"
               "{\n  x == 0 or (x > 0 and x / x == 1)\n}\n")
        self.assertEqual(answers(div), ["unsat"] * 3)
        self.assertIn("sat", answers(div.replace("x > 0 and ", "").replace("x == 0 or ", "")))
        nested = ("fn distance(x: u32) -> r: u32\n  post true\n"
                  "{\n  if x > 0 { if x > 1 { x - 2 } else { x - 1 } } else { 0 }\n}\n")
        self.assertEqual(answers(nested), ["unsat"] * 3)
        self.assertIn("sat", answers(nested.replace("x - 1", "x - 2")))
        chain = "fn bounded(x: u32) -> r: bool\n  post true\n{\n  0 < x <= 100 / x\n}\n"
        self.assertEqual(answers(chain), ["unsat"] * 3)
        self.assertIn("sat", answers(chain.replace("0 < x", "0 <= x")))
        # Cyclic contracts cannot be used to discharge one another.
        cycle = ("fn alpha(x: u32) -> r: u32\n  post r == x\n{\n  beta(x)\n}\n"
                 "fn beta(x: u32) -> r: u32\n  post r == x\n{\n  alpha(x)\n}\n")
        with self.assertRaisesRegex(Diagnostic, "unsupported_vc|missing_measure"):
            emit_smt(cycle)

    def test_guard_abi_compatibility(self):
        self.assertEqual(self.run_tool(STEP, "step", 5)["error"]["variant"], "unsupported_vc")
        abi, guard = self.run_tool(STEP, "step", 6)["wasm_bytes"].split(b"\0", 1)
        self.assertEqual(abi, bytes([2, 2]))
        self.assertIn(b"true and (x < 100)", guard)
        self.assertTrue(self.run_tool(guard, "step")["ok"])

    def test_binary_witness_and_tampering(self):
        rows = [(2, LinExpr.of_var("x")), (1, LinExpr.of_var("x", -2) + 5)]
        wide = [(1, LinExpr.of_var(f"x{i}", sign)) for i in range(40) for sign in (-1, 1)]
        wide.append((1, LinExpr.of_const(5)))
        self.assertEqual(self.run_tool(encode_witness(wide), mode=3)["wasm_bytes"], b"OK:5\n")
        payload = encode_witness(rows)
        self.assertEqual(self.run_tool(payload, mode=3)["wasm_bytes"], b"OK:5\n")
        for bad in [payload[:-1], bytes(len(payload)), payload[:7] + bytes(8) + payload[15:],
                    encode_witness(rows[:1]), encode_witness([(2, LinExpr.of_const(2**63))])]:
            self.assertFalse(self.run_tool(bad, mode=3)["ok"])
        cert = generate_certificate(STEP)
        verdict = replay_certificate(cert, STEP)
        self.assertGreater(verdict["stage2_farkas_nodes"], 0)
        with self.assertRaises(CertError):
            replay_certificate(cert, STEP.replace("= x + 1;", "= x + 2;"))

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "echo.daj"
        self.source.write_text(ECHO, newline="\n")
        self.pkg = self.root / "echo.dajpkg.json"
        self.wasm = self.root / "echo.wasm"
        (self.root / "input").mkdir()
        (self.root / "output").mkdir()
        (self.root / "input" / "a").write_bytes(b"abc")

    def test_package_cli_and_standalone_execution(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(daj.main(["package", str(self.source), "--entry", "echo",
                                       "--out", str(self.pkg)]), 0)
        self.source.unlink()
        with self.assertRaises(FileExistsError):
            package_daj_wasm(self.source, "echo", self.pkg)
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(daj.main(["run-pkg", str(self.pkg), "--file-input", "b=input/a",
                                       "--jail-dir", str(self.root), "--write-out", "output/b", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["result"], [97, 98, 99])
        self.assertEqual((self.root / "output" / "b").read_bytes(), b"abc")
        probe = """import sys
from pathlib import Path
from wasm_cap_host import run_daj_package
assert run_daj_package(Path(sys.argv[1]), {'b':[1,2]})['result'] == [1,2]
assert not {'z3', 'domain_library', 'canonical_wasm'} & sys.modules.keys()
"""
        script = self.root / "wasm_cap_host.py"
        shutil.copyfile(Path(__file__).with_name(script.name), script)
        subprocess.run([sys.executable, "-c", probe, str(self.pkg)], check=True, cwd=self.root)
        args = [sys.executable, "-I", str(script), self.pkg.name, "--jail-dir", ".", "--file-input", "b=input/a"]
        result = subprocess.run(args, check=True, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(json.loads(result.stdout), [97, 98, 99])

    def test_separate_compilation_across_source_and_linker_limits(self):
        # 300 linked functions, all of which must be compiled and called.
        program = "fn add0(x: u32) -> r: u32\n  post true\n{\n  x\n}\n"
        for i in range(1, 300):
            program += f"fn add{i}(x: u32) -> r: u32\n  post true\n{{\n  add{i-1}(x) + 1\n}}\n"
        # Each function is small but the combined source and binary both
        # exceed the fixed scratch buffers in the whole-module entry.
        lets = "".join(f"  let x{j}: u32 = x{j-1} + 1;\n" for j in range(1, 105))
        large = program.replace("  add", "  let x0: u32 = x;\n" + lets + "  add").replace("(x) + 1", "(x104) + 1")
        self.assertGreater(len(large), 524288)
        for source, increment in [(program, 1), (large, 105)]:
            self.source.write_text(source, newline="\n")
            out = self.root / ("long.wasm" if increment == 105 else "many.wasm")
            rep = compile_project_with_stage2(self.source, "add299", wasm_out=out)
            self.assertTrue(rep["ok"], rep.get("error"))
            self.assertEqual(rep["linker"], "python")
            self.assertTrue(rep["matches_python_canonical_bit_for_bit"])
            store = wasmtime.Store()
            module = wasmtime.Module(store.engine, out.read_bytes())
            run = wasmtime.Instance(store, module, []).exports(store)["run"]
            self.assertEqual(run(store, 1), 1 + increment * 299)
            if increment == 105:
                self.assertGreater(rep["wasm_size_bytes"], 262144)
        self.source.write_text(program + "fn broken() -> r: u32\n  post true\n{\n  missing\n}\n", newline="\n")
        self.assertFalse(compile_project_with_stage2(self.source, "add299")["ok"])

    def test_full_unsigned_literal_range(self):
        for n in (2**63, 2**64 - 1):
            source = f"fn wide() -> r: u64\n  post true\n{{\n  {n}\n}}\n"
            rep = self.run_tool(source, "wide")
            self.assertTrue(rep["ok"], rep.get("error"))
            self.assertEqual(rep["wasm_bytes"], CanonicalWasmCompiler([source]).compile_module("wide"))
        self.assertEqual(self.run_tool(source.replace(str(n), str(n + 1)), "wide")["error"]["variant"],
                         "num_overflow")

    def test_wasm32_allocation_checks_before_narrowing(self):
        from one_emit import _arena_wat
        wat = wasmtime.wat2wasm("(module " + _arena_wat(2**32 - 1) + ")")
        for data in (wat, self.run_tool(STEP, "step")["wasm_bytes"]):
            store = wasmtime.Store()
            module = wasmtime.Module(store.engine, data)
            exports = wasmtime.Instance(store, module, []).exports(store)
            memory = exports["memory"]
            self.assertEqual(memory.type(store).limits.max, 65536)
            self.assertEqual(exports["alloc"](store, 8191), 8)
            self.assertEqual(memory.size(store), 1)
            self.assertEqual(exports["alloc_bytes"](store, 1), 65536)
            self.assertEqual(memory.size(store), 2)
            for fn, n in (("alloc", 2**29 - 1), ("alloc_bytes", -1)):
                with self.assertRaises(wasmtime.Trap):
                    exports[fn](store, n)
                self.assertEqual(exports["arena_used"](store), 65544)

    def test_wide_wasm_signatures(self):
        params = ", ".join(f"x{i}: u32" for i in range(140))
        self.source.write_text(f"fn wide({params}) -> r: u32\n  post true\n{{\n  x139\n}}\n", newline="\n")
        result = compile_project_with_stage2(self.source, "wide", wasm_out=self.wasm)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertTrue(result["matches_python_canonical_bit_for_bit"])
        self.assertEqual(result["linker"], "stage2")
        store = wasmtime.Store()
        module = wasmtime.Module(store.engine, self.wasm.read_bytes())
        run = wasmtime.Instance(store, module, []).exports(store)["run"]
        self.assertEqual(run(store, *range(140)), 139)

    def test_oversized_unit_is_built_by_resized_daj(self):
        # One body needs more live local slots than the bootstrap compiler.
        lets = "".join(f"  let v{i}: u32 = {i};\n" for i in range(300))
        # Also exceed the compact compiler's declaration table.
        types = "".join(f"type T{i} = u32 valid true\n" for i in range(260))
        src = types + "fn many() -> r: u32\n  post true\n{\n" + lets + "  v299\n}\n"
        self.source.write_text(src, newline="\n")
        result = compile_project_with_stage2(self.source, "many", wasm_out=self.wasm)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertGreater(result["compiler_storage_factor"], 1)
        self.assertTrue(result["matches_python_canonical_bit_for_bit"])
        store = wasmtime.Store()
        module = wasmtime.Module(store.engine, self.wasm.read_bytes())
        run = wasmtime.Instance(store, module, []).exports(store)["run"]
        self.assertEqual(run(store), 299)

    def test_packed_bytes_are_unsigned(self):
        self.source.write_text("fn first(a: [1]u8) -> r: u8\n  post r == a[0]\n{\n  a[0]\n}\n", newline="\n")
        package_daj_wasm(self.source, "first", self.pkg)
        for value in [0, 127, 128, 255]:
            self.assertEqual(run_daj_package(self.pkg, {"a": [value]})["result"], value)

    def test_large_cli_check_format_and_proof_exports(self):
        self.source.write_text("# " + "x" * 4800 + "\n" + STEP, newline="\n")
        check = StringIO()
        with redirect_stdout(check):
            self.assertEqual(daj.main(["selfhost", "check", str(self.source), "--json"]), 0)
        self.assertEqual(json.loads(check.getvalue())["open_proof_count"], 1)
        self.assertEqual(daj.main(["selfhost", "fmt", str(self.source), "--check"]), 0)
        smt = self.root / "step.smt2"
        self.assertEqual(daj.main(["selfhost", "smt", str(self.source), "--out", str(smt)]), 0)
        self.assertIn("(check-sat)", smt.read_text())
        cert = self.root / "step.dajcert"
        cert.write_text(json.dumps(generate_certificate(STEP)))
        with redirect_stdout(StringIO()):
            self.assertEqual(daj.main(["selfhost", "check-cert", str(self.source), "--cert", str(cert)]), 0)

    def test_host_grants_quota_and_abi(self):
        package_daj_wasm(self.source, "echo", self.pkg, max_io_bytes=4)
        for path in ["input/../a", "input//a", "input/CON", "input/a:1", "input\\a", "output/a", "/a"]:
            with self.subTest(path=path), self.assertRaises(HostCapabilityError):
                run_daj_package(self.pkg, base_dir=self.root, file_inputs={"b": path})
        with self.assertRaisesRegex(HostCapabilityError, "PERMISSION_DENIED"):
            run_daj_package(self.pkg, file_inputs={"b": "input/a"})
        with self.assertRaisesRegex(HostCapabilityError, "QUOTA_EXCEEDED"):
            run_daj_package(self.pkg, base_dir=self.root, file_inputs={"b": "input/a"}, write_output_to="output/a")
        self.assertFalse((self.root / "output" / "a").exists())
        for bad in [[], [0] * 17, {"used": 17, "data": [0] * 16}, [True]]:
            with self.subTest(bad=bad), self.assertRaises(HostCapabilityError):
                run_daj_package(self.pkg, {} if bad == [] else {"b": bad})

    def test_package_requires_proof_and_checks_runtime_budgets(self):
        self.source.write_text(STEP, newline="\n")
        with self.assertRaisesRegex(HostCapabilityError, "total entry"):
            package_daj_wasm(self.source, "step", self.pkg)
        self.source.write_text(ECHO.replace("r.used == b.used", "r.used == 0"), newline="\n")
        with self.assertRaises(Diagnostic):
            package_daj_wasm(self.source, "echo", self.pkg)
        self.assertFalse(self.wasm.exists())
        self.source.write_text(ECHO, newline="\n")
        manifest = package_daj_wasm(self.source, "echo", self.pkg, fuel=1)
        with self.assertRaisesRegex(HostCapabilityError, "FUEL"):
            run_daj_package(self.pkg, {"b": []})
        manifest["budgets"].update(fuel=100000, max_memory_pages=1)
        self.pkg.write_text(json.dumps(manifest))
        self.assertEqual(run_daj_package(self.pkg, {"b": [255]})["result"], [255])
        manifest["budgets"]["max_memory_pages"] = 0
        self.pkg.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(HostCapabilityError, "BAD_MANIFEST"):
            run_daj_package(self.pkg, {"b": []})
        manifest["budgets"]["max_memory_pages"] = 1
        imported = wasmtime.wat2wasm('(module (import "os" "io" (func)))')
        self.wasm.write_bytes(imported)
        with self.assertRaisesRegex(HostCapabilityError, "INTEGRITY_MISMATCH"):
            run_daj_package(self.pkg, {"b": []})
        manifest.update(wasm_sha256=sha256(imported).hexdigest(), wasm_size_bytes=len(imported))
        self.pkg.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(HostCapabilityError, "IMPORTS_FORBIDDEN"):
            run_daj_package(self.pkg, {"b": []})

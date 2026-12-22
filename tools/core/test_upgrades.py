"""Canonical component, local lint and CI regression tests."""

from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from daj import main
from discovery import compare, describe_match
from executable_core import validate
from library import Library, declaration, resolve
from library_io import load, save
from lower_program import dependencies, lower
from parser import parse
from test_library import ENTRIES, EXAMPLES, component, interface
from tree import Diagnostic
from upgrade import plan, proposal
from upgrade_review import publish


ANY = ENTRIES["search"]
FIRST = ENTRIES["first"]
LOWER = ENTRIES["lower"]
PRESENT = (EXAMPLES / "present.daj").read_text(encoding="utf-8")
SPEC = (EXAMPLES / "present.spec.daj").read_text(encoding="utf-8")
LOOKUP = component(SPEC, "enabled and first(xs, key) is some(i)")


class Upgrades(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.early = Library([ANY])
        cls.current = Library([FIRST, LOWER], base=cls.early)

    def test_order_independent_admission_and_history(self):
        for entries in ([FIRST, LOWER, ANY], [ANY, LOWER, FIRST]):
            lib = Library(entries)
            self.assertEqual(lib.snapshot, self.current.snapshot)
            self.assertEqual(lib.interface("search")["replacement"], "first")
            self.assertEqual(lib.interface("search")["search"][0]["status"], "compatible")
            self.assertEqual(lib.interface("first")["search"][0]["status"], "incompatible")
            self.assertEqual(lib.find(interface("search"))[0]["name"], "first")
            with self.assertRaisesRegex(Diagnostic, "DEPRECATED.*first"):
                lib.run("search", {"xs": [], "key": 0})
        self.assertEqual(self.early.run("search", {"xs": [2, 2], "key": 2}), {"some": 1})
        self.assertEqual(self.current.run("first", {"xs": [2, 2], "key": 2}), {"some": 0})
        with self.assertRaisesRegex(Diagnostic, "REUSE"):
            Library([ANY], base=Library([FIRST, LOWER]))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "current.dajlib"
            save(self.current, path)
            self.assertEqual(load(path).snapshot, self.current.snapshot)

    def test_atomic_migration_and_rejected_downgrade(self):
        before = Library([replace(LOOKUP, body=PRESENT)], base=self.early)
        with self.assertRaisesRegex(Diagnostic, "DEPRECATED.*first"):
            Library([LOWER, FIRST], base=before)
        after = Library([LOWER, FIRST, LOOKUP], base=before)
        self.assertIn("first", after.interface("present")["imports"])
        self.assertIn("search", before.interface("present")["imports"])
        weak = component("fn yes() -> r: bool\n post true", "true")
        strong = component("fn yes() -> r: bool\n post r", "true")
        with self.assertRaisesRegex(Diagnostic, "INCOMPATIBLE"):
            Library([weak], base=Library([strong]))

    def test_logical_equivalence_and_looser_requests(self):
        exact = component("fn step(x: u32) -> r: u32\n pre x < 100\n post r == x + 1", "x + 1")
        equivalent = component("fn next_value(y: u32) -> z: u32\n pre y <= 99\n post z - 1 == y", "1 + y")
        looser = component("fn increase(y: u32) -> z: u32\n pre y < 100\n post z > y", "y + 2")
        lib = Library([exact])
        for request, relationship in ((equivalent, "equivalent"), (looser, "stronger")):
            wanted = declaration(request.spec)
            match, = lib.find(wanted)
            self.assertEqual(match["relationship"], relationship)
            with self.assertRaisesRegex(Diagnostic, "REUSE"):
                Library([request], base=lib)
            new, _, changes, _ = proposal(lib, wanted, request.body, "rust")
            self.assertIn("{ step(y) }", new)
            self.assertIn("same inputs" if request == equivalent else "rules out", changes[0])
        # The looser result condition does not excuse an unsupported input.
        too_wide = declaration(looser.spec.replace("y < 100", "y <= 100"))
        gap, = lib.find(too_wide)
        self.assertEqual(gap["status"], "incompatible")
        self.assertEqual(gap["example"]["inputs"], {"y": 100})
        narrower = declaration(equivalent.spec.replace("y <= 99", "y < 20"))
        match, = lib.find(narrower)
        self.assertEqual(match["relationship"], "stronger")
        self.assertEqual(match["reverse_example"]["gap"], "precondition")
        with patch("discovery.compare", side_effect=[dict(status="compatible"),
                                                     dict(status="open", reason="timeout")]):
            result = describe_match(narrower, declaration(exact.spec))
            self.assertEqual(result["relationship"], "compatible")
            self.assertEqual(result["reverse_reason"], "timeout")

    def test_conflicting_successors_and_unknowns(self):
        weak = component("fn any_value() -> r: bool\n post true", "not false")
        one = component("fn yes() -> r: bool\n post r", "true")
        zero = component("fn no() -> r: bool\n post not r", "false")
        with self.assertRaisesRegex(Diagnostic, "AMBIGUOUS"):
            Library([weak, one, zero])
        with self.assertRaisesRegex(ValueError, "multiple valid alternatives"):
            proposal(Library([one, zero]), declaration(weak.spec), weak.body, "rust")
        with patch("admission.compare", side_effect=[dict(status="compatible"), dict(status="open")]):
            with self.assertRaisesRegex(Diagnostic, "UNKNOWN"):
                Library([one, zero])

    def test_shadowed_parameter_local_binder_and_core(self):
        spec = "fn demo[n](xs: [n]i32, key: i32) -> r: u32\n pre sorted(xs)\n post r <= n"
        body = spec + "\n{ lower(xs, key) }"
        for source in (body.replace("key", "lower"),
                       spec + "\n{ let lower = key; lower(xs, lower) }",
                       body.replace("r <= n", "all lower < n: r <= n")):
            with self.assertRaisesRegex(Diagnostic, "NAME"):
                lower(parse(source), imports=[interface("lower")])
        p = lower(parse(body), imports=[interface("lower")])
        with self.assertRaisesRegex(Diagnostic, "CORE.*shadowed"):
            validate(replace(p, contract=declaration(spec.replace("key", "lower"))))
        # Comparing declarations still works even if names collide.
        request = declaration(LOWER.spec.replace("fn lower", "fn demo").replace("key", "lower"))
        self.assertEqual(compare(request, interface("lower"))["status"], "compatible")

    def test_unsupported_is_not_missing_import(self):
        for call in ("ok(x)", "Percent(x)", "atomic_add(x); x", "map(x)", "err(x)"):
            source = parse(f"fn demo(x: i32) -> r: i32\n post true\n{{ {call} }}")
            with self.assertRaisesRegex(Diagnostic, "UNSUPPORTED"):
                resolve(source, self.current._programs)
        for clause in ("r == lookup(x)", "lookup(x) == r"):
            module = parse(f"fn demo(x: i32) -> r: i32\n post {clause}\n{{ x }}")
            self.assertEqual(dependencies(module), [])
            with self.assertRaisesRegex(Diagnostic, "UNSUPPORTED.*executable"):
                resolve(module, self.current._programs)

    def test_extract_and_reuse_typed_subexpressions(self):
        both = component("fn both(x: bool, y: bool) -> r: bool\n post r == (x and y)", "x and y")
        wrapper = component("fn mixed(a: bool, b: bool, c: bool) -> r: bool\n post r == ((a and b) or c)",
                            "(a and b) or c")
        with self.assertRaisesRegex(Diagnostic, r"REUSE.*both\(a, b\)"):
            Library([wrapper, both])
        Library([replace(wrapper, body=wrapper.body.replace("{ (a and b)", "{ both(a, b)")), both])
        restricted = component(both.spec.replace(" post", " pre x\n post"), "x and y")
        Library([wrapper, restricted])  # No way to prove the proposed call's precondition.
        repeated = component("fn repeat(x: bool, y: bool) -> r: bool\n post true",
                             "(not (x and not y)) or (not (y and not x))")
        with self.assertRaisesRegex(Diagnostic, "EXTRACT"):
            Library([repeated])
        array = component("fn repeat[n](xs: [n]i32) -> r: bool\n pre n > 0\n post true",
                          "(not (xs[0] > 2)) or (not (xs[0] > 2))")
        with self.assertRaisesRegex(Diagnostic, r"helper\[n\]\(xs: \[n\]i32\)"):
            Library([array])
        multi = component("fn both(x: bool, y: bool) -> r: bool\n post r == (x and y)",
                          "let tmp = x and y; tmp")
        with self.assertRaisesRegex(Diagnostic, "REUSE.*both"):
            Library([multi, replace(wrapper, body=wrapper.body.replace("(a and b) or c }",
                                                                       "let v = a and b; v or c }"))])

    def test_local_lint_and_preserved_header(self):
        _, _, changes, _ = proposal(self.current, declaration(SPEC), PRESENT, "rust")
        self.assertIn("function `present`", changes[0])
        self.assertIn("line 5", changes[0])
        self.assertIn("from `enabled and search(xs, key) is some(i)`", changes[0])
        self.assertIn("to `enabled and first(xs, key) is some(i)`", changes[0])
        self.assertIn("library function `search` is deprecated", changes[0])
        self.assertIn(FIRST.purpose, changes[0])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "example.dajlib"
            save(self.current, path)
            out = StringIO()
            with redirect_stdout(out):
                status = main(["lint", str(EXAMPLES / "search.daj"), "--library", str(path), "--json"])
            self.assertEqual(status, 1)
            self.assertIn("first(xs, key)", json.loads(out.getvalue())["changes"][0])
            err = StringIO()
            with redirect_stderr(err):
                status = main(["lint", str(EXAMPLES / "search.daj"), "--library", str(path),
                               "--against", str(EXAMPLES / "first.spec.daj")])
            self.assertEqual(status, 2)
            self.assertIn("approved declaration", err.getvalue())
        source = (EXAMPLES / "search.original.daj").read_text(encoding="utf-8")
        new, pins, _, _ = proposal(self.current, interface("search"), source, "original")
        self.assertEqual(new.split("{")[0], source.split("{")[0])
        self.assertEqual(list(pins), ["first"])

    def test_patch_applies_once_and_rechecks_every_edit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = root / "app.toml"
            manifest.write_text('[[consumer]]\nspec="app.spec.daj"\nbody="app.daj"\n', encoding="utf-8")
            spec = root / "app.spec.daj"
            spec.write_bytes(SPEC.encode())
            path = root / "app.daj"
            text = "# search(xs, key) in a comment\n" + PRESENT
            path.write_bytes(text.encode())
            result = plan(manifest, self.current, root)
            self.assertEqual(path.read_bytes(), text.encode())
            self.assertIn("deprecated", result["changes"][0])
            subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "-"],
                           input=result["patch"].encode(), cwd=root, check=True)
            self.assertEqual(path.read_bytes(), text.replace("and search(", "and first(").encode())
            self.assertEqual(spec.read_bytes(), SPEC.encode())
            self.assertFalse(plan(manifest, self.current, root)["patch"])
            changed = replace(LOWER, body=LOWER.body.replace("measure hi - lo", "measure hi - lo + 1"))
            update = plan(manifest, Library([changed], base=self.current), root)
            self.assertIn("app.lock.json", update["patch"])
            self.assertNotIn("+++ b/app.daj", update["patch"])
            path.write_bytes(text.replace("enabled and search", "false and search").encode())
            with self.assertRaisesRegex(ValueError, "failed|open"):
                plan(manifest, self.current, root)

    def test_ci_draft_only_and_no_duplicate(self):
        result = dict(changes=["Upgrade lookup"], snapshot="abc", patch="diff")
        for provider in ("github", "gitlab"):
            for exists in (False, True):
                def fake(*args, **kw):
                    if args[1] == "rev-parse" and args[2] == "HEAD":
                        return "abc"
                    if args[1] == "ls-remote" and args[-1] == "refs/heads/main":
                        return "abc refs/heads/main"
                    if args[0] != "git" and args[2] == "list":
                        return "[{}]" if exists else "[]"
                    return ""
                with patch("upgrade_review.run", side_effect=fake) as cmd, redirect_stdout(StringIO()):
                    publish(result, provider, "main")
                calls = [c.args for c in cmd.call_args_list]
                self.assertEqual(any("push" in c for c in calls), not exists)
                self.assertEqual(any("--draft" in c for c in calls), not exists)
                self.assertFalse(any("merge" in c for c in calls))

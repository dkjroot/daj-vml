"""Registration, substitution, call semantics and negative controls for Milestone 4."""

from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from io import StringIO
from itertools import product
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import z3

from admit import admit
from daj import main
from discovery import digest, executable_id
from executable_core import validate
from execute import execute
from impl_verify import verify
from library import Library, Source, declaration
from library_io import manifest, load, save
from lower_program import lower
from parser import parse
from spec_logic import Budget, Inconclusive, count
from tree import Diagnostic


EXAMPLES = Path(__file__).parent / "examples"
ENTRIES = {declaration(s.spec).name: s for s in manifest(EXAMPLES / "library.toml")}
SORT = ENTRIES["sort"]
SELECTION, = manifest(EXAMPLES / "selection.toml")


def component(spec, body):
    return Source(spec, spec + "\n{ " + body + " }", "test operation", "test gap",
                  decision="private", reason="Test fixture.", parts="For this regression only.")


def interface(name):
    return declaration(ENTRIES[name].spec)


class Composition(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = Library(ENTRIES.values())

    def rejects(self, code, fn, *args, **kwargs):
        with self.assertRaises(Diagnostic) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def test_linked_programs_against_independent_oracles(self):
        self.assertEqual(len(self.lib.records), 7)
        for size in range(5):
            for values in product((-2**31, 0, 2**31 - 1), repeat=size):
                xs = list(values)
                if size:
                    self.assertEqual(self.lib.run("minimum", {"xs": xs}), min(xs))
                    self.assertEqual(self.lib.run("maximum", {"values": xs}), max(xs))
                for key in (-2**31, 0, 1):
                    self.assertEqual(self.lib.run("has", {"xs": xs, "key": key}), key in xs)
                    actual = self.lib.run("first", {"xs": sorted(xs), "key": key})
                    expected = {"some": sorted(xs).index(key)} if key in xs else None
                    self.assertEqual(actual, expected)
                self.assertEqual(xs, list(values))
        self.rejects("PRECONDITION", self.lib.run, "minimum", {"xs": []})
        self.rejects("FUEL", self.lib.run, "has", {"xs": [1, 2], "key": 1}, fuel=12)

    def test_submission_review_required_even_for_private_components(self):
        self.rejects("REVIEW", Library, [replace(SORT, parts="")])
        self.rejects("REVIEW", Library, [replace(SORT, decision="publish")])
        self.assertEqual(self.lib.interface("sort")["review"]["decision"], "candidate")

    def test_conditional_proof_sees_only_direct_interfaces(self):
        module = parse(ENTRIES["has"].body)
        program = lower(module, imports=[interface("first"), interface("sort")])
        with patch("impl_verify.execute", side_effect=AssertionError("body exposed")):
            report = verify(program, interface("has"))
        self.assertEqual(report["status"], "conditional")
        self.assertEqual(report["requires"], ["first", "sort"])
        self.rejects("LINK", execute, program, {"xs": [], "key": 3})
        with patch("library.execute", side_effect=Diagnostic("FUEL", module.at, "limit")):
            self.assertEqual(self.lib.prove(module, interface("has"))["status"], "open")
        linked = self.lib.prove(module, interface("has"))
        self.assertEqual(linked["status"], "verified")
        self.assertEqual(linked["imports"], self.lib.records["has"]["imports"])
        self.assertNotIn("lower", linked["imports"])

    def test_first_match_requires_stronger_contract(self):
        wanted = interface("first")
        candidates = {m["name"]: m for m in self.lib.find(wanted)}
        self.assertEqual(candidates["first"]["status"], "compatible")
        gap = candidates["search"]
        self.assertEqual(gap["status"], "incompatible")
        example = gap["example"]
        admit(interface("search"), example["inputs"], example["result"])
        self.rejects("POSTCONDITION", admit, wanted, example["inputs"], example["result"])
        xs, key = example["inputs"]["xs"], example["inputs"]["key"]
        self.assertGreater(example["result"]["some"], xs.index(key))
        bad = parse((EXAMPLES / "first.bad.daj").read_text(encoding="utf-8"))
        self.rejects("DEPRECATED", self.lib.prove, bad, wanted)
        old = Library([ENTRIES["search"]])
        proof = old.prove(bad, wanted)
        self.assertEqual((proof["status"], proof["issue"]["code"]), ("failed", "POSTCONDITION"))
        self.assertEqual(proof["execution"]["code"], "POSTCONDITION")
        # Substitution also works in the stronger direction under another name.
        request = declaration(ENTRIES["search"].spec.replace("fn search", "fn lookup"))
        self.assertEqual([m["status"] for m in self.lib.find(request)], ["compatible"] * 2)

    def test_preconditions_and_guarded_calls(self):
        spec = "fn exists[n](xs: [n]i32, key: i32) -> r: bool\n post r == contains(xs, key)"
        bad = component(spec, "first(xs, key) is some(i)")
        report = self.lib.prove(parse(bad.body), declaration(spec))
        self.assertEqual(report["issue"]["code"], "CALL_PRE")
        self.assertEqual(report["execution"]["code"], "CALL_PRE")
        unguarded = declaration(ENTRIES["search"].spec.replace("  pre sorted(xs)\n", ""))
        for row in self.lib.find(unguarded):
            self.assertEqual(row["example"]["gap"], "precondition")
        safe = component("fn positive[n](xs: [n]i32) -> r: bool\n post n == 0 => not r",
                         "n > 0 and minimum(xs) > 0")
        lib = Library([safe], base=self.lib)
        self.assertFalse(lib.run("positive", {"xs": []}))
        self.assertTrue(lib.run("positive", {"xs": [2, 1]}))

    def test_multiple_results_are_not_one_chosen_value(self):
        choice = component("fn choose() -> r: bool\n post true", "true")
        parent = component("fn agree() -> r: bool\n post r", "choose() == choose()")
        lib = Library([choice])
        report = lib.prove(parse(parent.body), declaration(parent.spec))
        self.assertEqual(report["status"], "open")
        self.assertEqual(report["issue"]["code"], "POSTCONDITION")

    def test_no_assumptions_from_skipped_calls(self):
        constrained = component("fn yes(x: bool) -> r: bool\n pre x\n post r", "true")
        caller = component("fn bad(x: bool) -> r: bool\n post r", "x and yes(x)")
        lib = Library([constrained])
        report = lib.prove(parse(caller.body), declaration(caller.spec))
        self.assertEqual(report["issue"]["code"], "POSTCONDITION")

    def test_exact_pins_and_proof_reuse(self):
        with patch("library.verify", wraps=verify) as verifier:
            updated = Library([SELECTION], base=self.lib)
        self.assertEqual([c.args[1].name for c in verifier.call_args_list], ["sort"])
        old, new = self.lib.records, updated.records
        self.assertNotEqual(self.lib.snapshot, updated.snapshot)
        self.assertEqual(old["sort"]["contract"], new["sort"]["contract"])
        for name in ("minimum", "maximum", "has"):
            self.assertEqual(new[name]["proof"], "reused")
            self.assertEqual(old[name]["proof_key"], new[name]["proof_key"])
            self.assertNotEqual(old[name]["revision"], new[name]["revision"])
            self.assertEqual(new[name]["imports"]["sort"], new["sort"]["revision"])
        self.assertEqual(old["first"]["revision"], new["first"]["revision"])
        self.assertEqual(updated.run("maximum", {"values": [1, 8, 8]}), 8)

    def test_contract_change_rechecks_users_and_failed_update_preserves_base(self):
        extra = SORT.spec + "  post true\n"
        updated = Library([replace(SORT, spec=extra, body=SORT.body.replace(SORT.spec, extra))],
                          base=self.lib)
        checked = {k for k, r in updated.records.items() if r["proof"] == "checked"}
        self.assertEqual(checked, {"sort", "minimum", "maximum", "has"})
        weak = SORT.spec.split("  post all")[0]
        broken = replace(SORT, spec=weak, body=SORT.body.replace(SORT.spec, weak))
        error = self.rejects("UNKNOWN", Library, [broken], base=self.lib, timeout_ms=2000)
        self.assertIn("has POSTCONDITION", str(error))
        self.assertEqual(self.lib.run("minimum", {"xs": [3, 1, 3]}), 1)
        self.rejects("FIXED", Library, [replace(SORT, spec=weak)], base=self.lib)

    def test_renamed_and_equivalent_definitions(self):
        def rename(text):
            names = {"sort": "order", "xs": "items", "ys": "work", "tmp": "swap", "n": "size"}
            return re.sub(r"\b\w+\b", lambda m: names.get(m[0], m[0]), text)

        copy = replace(SORT, spec=rename(SORT.spec), body=rename(SORT.body))
        self.rejects("COPY", Library, [copy], base=self.lib)
        other = replace(copy, body=rename(SELECTION.body))
        self.rejects("REUSE", Library, [other], base=self.lib)
        self.assertEqual(executable_id(lower(parse(SORT.body))),
                         executable_id(lower(parse((EXAMPLES / "sort.original.daj").read_text(
                             encoding="utf-8"), "original"))))

    def test_count_consequence_against_explicit_finite_arrays(self):
        # Independent of histogram abstraction. For arbitrary integer elements,
        # full counts over the distinct keys of one array imply both inclusions.
        for n in range(6):
            a, b = [[z3.FreshInt() for _ in range(n)] for _ in range(2)]
            premise = z3.And(*(count(a, x) == count(b, x) for x in a))
            for xs, ys in ((a, b), (b, a)):
                missing = z3.Or(*(z3.And(*(x != y for y in ys)) for x in xs))
                self.assertIsNone(Budget(3000).query(premise, missing))

    def test_transitive_link_and_unchanged_intermediate_interface(self):
        identity = component("fn identity(x: bool) -> r: bool\n post r == x", "x")
        flip = component("fn flip(x: bool) -> r: bool\n post r != x", "not identity(x)")
        wrapper = component("fn enabled(x: bool, y: bool) -> r: bool\n post r == (x and not y)",
                            "x and flip(y)")
        original = Library([wrapper, identity, flip])
        replacement = replace(identity, body=identity.body.replace("{ x }", "{ not not x }"))
        updated = Library([replacement], base=original)
        self.assertEqual(updated.records["enabled"]["proof"], "reused")
        self.assertNotEqual(original.records["enabled"]["revision"], updated.records["enabled"]["revision"])
        self.assertTrue(updated.run("enabled", {"x": True, "y": False}))
        bad = replace(identity, body=identity.body.replace("{ x }", "{ false }"))
        self.rejects("REJECTED", Library, [bad], base=original)
        self.assertTrue(original.run("identity", {"x": True}))

    def test_weak_multiplicity_clauses_cannot_supply_membership(self):
        # Even on the empty prefix or with a repeated constant key, no
        # caller may infer the full permutation property.
        for line in ("all k < 0: count(r, xs[k]) == count(xs, xs[k])",
                     "all k < n: count(r, 0) == count(xs, 0)",
                     "all k < n: count(r, xs[k]) == count(r, xs[k])"):
            weakened = SORT.spec.split("  post all")[0] + "  post " + line + "\n"
            decl = declaration(weakened)
            p = lower(parse(ENTRIES["minimum"].body), imports=[decl])
            report = verify(p, interface("minimum"), timeout_ms=1500)
            self.assertEqual(report["status"], "open", line)

    def test_missing_recursive_and_mistyped_calls(self):
        self.rejects("LINK", Library, [ENTRIES["first"]])
        foo = component("fn foo() -> r: u8\n post true", "bar()")
        bar = component("fn bar() -> r: u8\n post true", "foo()")
        self.rejects("CYCLE", Library, [foo, bar])
        self.rejects("NAME", Library, [SORT, SORT])
        for call in ("sort()", "sort(xs, xs)", "sort(n)"):
            broken = ENTRIES["minimum"].body.replace("sort(xs)", call)
            self.rejects("TYPE", lower, parse(broken), imports=[interface("sort")])
        minimum = lower(parse(ENTRIES["minimum"].body), imports=[interface("sort")])
        self.rejects("CORE", validate, replace(minimum, imports=()))
        self.rejects("CORE", validate, replace(minimum, imports=(interface("search"),)))
        damaged = replace(minimum.body.args[0].args[0], type="[n]u32")
        binding = replace(minimum.body.args[0], args=(damaged,))
        block = replace(minimum.body, args=(binding, minimum.body.args[1]))
        self.rejects("CORE", validate, replace(minimum, body=block))

    def test_unproved_callee_never_authorises_caller(self):
        impossible = component("fn bogus() -> r: u8\n post false", "0")
        dependent = component("fn use_it() -> r: u8\n post r == 7", "bogus()")
        self.rejects("REJECTED", Library, [dependent, impossible])
        with patch.object(Budget, "query", side_effect=Inconclusive("timeout")):
            self.rejects("UNKNOWN", Library, [SORT])

    def test_snapshot_is_rebuilt_and_no_clobber(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "library.dajlib"
            save(self.lib, path)
            with self.assertRaises(FileExistsError):
                save(self.lib, path)
            self.assertEqual(load(path).snapshot, self.lib.snapshot)
            raw = json.loads(path.read_text(encoding="utf-8"))
            next(row for row in raw["sources"] if row["spec"] == SORT.spec)["body"] = SORT.spec + "{ xs }"
            path.write_text(json.dumps(raw), encoding="utf-8")
            self.rejects("PIN", load, path)
            # Even a newly checksummed bundle cannot supply its own proof.
            del raw["checksum"]
            path.write_text(json.dumps(dict(raw, checksum=digest(raw))), encoding="utf-8")
            self.rejects("REJECTED", load, path)

    def test_cli(self):
        def cli(*argv, expected=0):
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main([str(a) for a in argv])
            self.assertEqual(code, expected, err.getvalue())
            return json.loads(out.getvalue())

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.dajlib"
            built = cli("register", EXAMPLES / "library.toml", "--out", path, "--json")
            row = cli("library", path, "--show", "first", "--json")
            self.assertNotIn("body", row)
            self.assertEqual(row["spec"], ENTRIES["first"].spec)
            found = cli("library", path, "--find", EXAMPLES / "first.spec.daj", "--json")
            self.assertEqual(found["snapshot"], built["snapshot"])
            self.assertTrue(cli("library", path, "--run", "has", "--inputs", EXAMPLES / "has.json"))
            proof = cli("verify", EXAMPLES / "first.daj", "--against", EXAMPLES / "first.spec.daj",
                        "--library", path, "--json")
            self.assertEqual(proof["status"], "verified")

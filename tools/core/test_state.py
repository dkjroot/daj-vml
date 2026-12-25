"""Exercise model admission, frame inclusion, concrete execution and discovery."""

from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import json
import unittest

from daj import main
from core_check import validate
from core_ir import Expr
from domain_core import Checker
from domain_lab import documents, baseline
from domain_library import Catalogue, function
from domain_run import Machine
from library_io import read
from parser import parse
from state_lab import MANIFEST, check_transitions
from test_domain import build
from tree import Diagnostic

HERE = MANIFEST.parent
TYPES = """type Row = { a: u32, b: u32 } valid a <= b
cap Box model rows: [2]Row
type Error = failed"""
PUT = """fn put(box: &Box, i: u32, n: u32) -> r: u32
 pre i < 2
 pre n <= box.rows[i].b
 changes box.rows[i].a
 post box.rows[i].a == n
 post r == n"""
SET = "box.rows[i].a = n; n"
VALUE = {"rows": [{"a": 2, "b": 4}, {"a": 3, "b": 7}]}


class State(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = Catalogue.load(MANIFEST)
        cls.inputs = json.loads(read(HERE / "rename.json"))

    def rejects(self, code, action, *args, **kwargs):
        with self.assertRaises(Diagnostic) as failure:
            action(*args, **kwargs)
        self.assertEqual(failure.exception.code, code, failure.exception.message)
        return failure.exception

    def test_all_outcomes_and_trial_controls(self):
        with redirect_stdout(StringIO()):
            _, cases = baseline(documents())
        self.assertEqual(len(cases), 3)
        self.assertEqual(check_transitions(self.lib), 96)
        before = deepcopy(self.inputs)
        self.assertEqual(self.lib.run("rename", before)["result"], {"ok": 8})
        self.assertEqual(before, self.inputs)
        self.assertEqual(self.lib.records["Docs"]["category"], "capability")
        self.assertIn("Docs", self.lib.records["rename"]["types"])
        self.assertIn("Document", self.lib.records["current"]["private_dependencies"])
        self.assertEqual(self.lib.records["successor"]["private_dependencies"], [])

    def test_read_as_identifier_and_loan_modifier(self):
        read = "fn get(b: &read Box) -> r: u32\n post r == b.rows[0].a"
        check = "fn see(read: &Box) -> r: bool\n post r == (read.rows[0].a == 0)"
        for arg in ("&read", "&read read"):
            target = read if arg == "&read read" else read.replace("&read ", "&")
            build(TYPES, (target, "b.rows[0].a"), (check, f"get({arg}) == 0"))

    def test_loan_rules_survive_bypassing_the_front_end(self):
        caller = "fn save(s: &Box) -> r: u32\n changes s.rows[0].a\n post r == 0"
        lib = build(TYPES, (PUT, SET), (caller, "put(&s, 0, 0)"))
        fn = lib.functions["save"]
        call, = fn.body.args
        loan, index, value = call.args
        cell, = fn.changes
        write = Expr("write", "u32", fn.at, "a", (cell, value))
        for bad in (cell, Expr("block", "u32", fn.at, args=(write, value))):
            damaged = replace(call, args=(loan, index, bad))
            with self.assertRaisesRegex(Diagnostic, "overlapping loan"):
                validate(replace(fn, body=replace(fn.body, args=(damaged,))), lib.types, {"put": lib.functions["put"]})
        computed = replace(cell, args=(Expr("+", "u32", fn.at, args=(index, index)),))
        with self.assertRaisesRegex(Diagnostic, "row index"):
            validate(replace(fn, changes=(computed,)), lib.types, {"put": lib.functions["put"]})

    def test_json_admission(self):
        for value in (None, {}, {"docs": []}, {"docs": [0, 1, 2]}, {"docs": [0]*4}):
            self.rejects("INPUT", self.lib.run, "rename", {**self.inputs, "db": value})
        for value in (dict(title=0), dict(id=3)):
            self.rejects("INVALID", self.lib.run, "rename", {**self.inputs, **value})
        raw = deepcopy(self.inputs)
        raw["db"]["docs"][0]["title"] = 0
        self.rejects("INVALID", self.lib.run, "rename", raw)

    def test_harmful_helper_and_early_write_replay(self):
        for file, code in (("retitle.bad.daj", "FRAME"), ("retitle.early.daj", "POSTCONDITION")):
            source = read(HERE / file)
            issue = self.rejects(code, Catalogue.load, MANIFEST, override=("retitle", source))
            self.assertIn("Execution reproduced", issue.message)
            fn = Checker(self.lib.types, self.lib.functions).function(function(source, body=True))
            machine = Machine(self.lib.types, self.lib.functions)
            self.rejects(code, machine.run, fn, issue.witness)

    def test_broader_helper_rejected_at_call_even_when_unused(self):
        # The helper is separately allowed to clear the body. Its caller never is.
        for file in ("retitle.daj", "retitle.bad.daj"):
            sources = self.lib.raw.copy()
            spec, _ = sources["retitle"]
            sources["retitle"] = tuple(t.replace("changes ", "changes db.docs[u32(id)].body, ")
                                       for t in (spec, read(HERE / file)))
            reviews = {k: v["review"] for k, v in self.lib.records.items() if k != "Percent"}
            issue = self.rejects("FRAME", Catalogue, read(HERE / "types.daj"), sources, reviews)
            self.assertIn("rename: retitle", issue.message)
            self.assertIn("body", issue.message)

    def test_failed_attempt_cannot_restore_an_unauthorised_write(self):
        spec = """fn f(s: &Box) -> r: bool ! Error
 post r is err(failed)"""
        self.rejects("FRAME", build, TYPES,
                     (spec, "let was = s.rows[1].a; s.rows[1].a = 0; s.rows[1].a = was; err(failed)"))
        spec = spec.replace(" post", " changes s.rows[1].a\n post")
        lib = build(TYPES, (spec, "s.rows[1].a = 0; err(failed)"))
        answer = lib.run("f", {"s": VALUE})
        self.assertEqual(answer["result"], {"err": "failed"})
        self.assertEqual(answer["state"]["s"]["rows"][1]["a"], 0)
        self.assertEqual(VALUE["rows"][1]["a"], 3)

    def test_row_validity_indices_and_defined_poststates(self):
        self.rejects("INVALID", build, TYPES, (PUT.replace(" pre n <= box.rows[i].b\n", ""), SET))
        self.rejects("BOUNDS", build, TYPES, (PUT.replace(" pre i < 2\n", ""), SET))
        self.rejects("BOUNDS", build, TYPES, (PUT.replace("changes box.rows[i]", "changes box.rows[2]"), SET))
        self.rejects("FRAME", build, TYPES, (PUT, SET.replace("[i]", "[1]")))
        self.rejects("TYPE", build, TYPES, (PUT, "old(box.rows[i].a)"))
        self.rejects("INDEX", build, TYPES, (PUT, SET.replace("[i]", "[i + 0]")))
        # A legal alternative poststate can make a clause undefined even if this implementation never does.
        spec = """fn f(s: &Box) -> r: bool
 pre s.rows[0].a > 0
 changes s.rows[0].a
 post 1 / s.rows[0].a >= 0"""
        self.rejects("UNKNOWN", build, TYPES, (spec, "true"))

    def test_unforgeable_call_scoped_loans(self):
        for bad in ("[0]Row", "[9]Row", "[1]u32", "[1]Box"):
            self.rejects("TYPE", build, TYPES.replace("[2]Row", bad))
        self.rejects("TYPE", build, TYPES + "\ntype Leaked = { s: Box } valid true")
        self.rejects("TYPE", build, TYPES, (PUT.replace("&Box", "Box"), SET))
        self.rejects("CAPABILITY", build, TYPES, (PUT.replace("&Box", "&read Box"), SET))
        self.rejects("CAPABILITY", build, TYPES, (PUT.replace("i: u32", "s: &Box, i: u32"), SET))
        self.rejects("CAPABILITY", build, TYPES, (PUT, "let stolen = box; n"))
        caller = """fn zero(s: &Box) -> r: u32
 changes s.rows[0].a
 post r == 0"""
        for call in ("put(s, 0, 0)", "put(&read s, 0, 0)", "put(&s, 0, s.rows[0].a)"):
            self.rejects("CAPABILITY", build, TYPES, (PUT, SET), (caller, call))
        read_only = "fn zero(s: &read Box) -> r: u32\n post r == 0"
        self.rejects("CAPABILITY", build, TYPES, (PUT, SET), (read_only, "put(&s, 0, 0)"))
        self.rejects("SYNTAX", parse, PUT, "original", domain=True)

    def test_branch_guarded_subframes_and_call_preconditions(self):
        spec = """fn maybe(s: &Box, i: u32, j: u32) -> r: bool
 pre i < 2
 changes s.rows[i].a
 post r == (i == j)
 post r => s.rows[i].a == 0
 post not r => s.rows[i].a == old(s.rows[i].a)"""
        body = "if i == j { put(&s, j, 0) == 0 } else { false }"
        lib = build(TYPES, (PUT, SET), (spec, body))
        for j in (0, 1, 2**32-1):
            result = lib.run("maybe", dict(s=VALUE, i=1, j=j))
            self.assertEqual(result["result"], j == 1)
            self.assertEqual(result["state"]["s"]["rows"][1]["a"], 0 if j == 1 else 3)
        self.rejects("CALL_PRE", build, TYPES, (PUT, SET), (spec, body.replace("i == j", "true")))
        self.rejects("FRAME", build, TYPES, (PUT, SET), (spec, body.replace("i == j", "j < 2")))

    def test_old_is_local_to_each_call(self):
        step = """fn step(s: &Box) -> r: u32
 pre s.rows[0].a < s.rows[0].b
 changes s.rows[0].a
 post s.rows[0].a == old(s.rows[0].a) + 1
 post r == s.rows[0].a"""
        twice = """fn twice(s: &Box, i: u32) -> r: u32
 pre i == 0
 pre s.rows[i].a + 2 <= s.rows[i].b
 changes s.rows[i].a
 post s.rows[i].a == old(s.rows[i].a) + 2
 post r == s.rows[i].a"""
        lib = build(TYPES, (step, "s.rows[0].a = s.rows[0].a + 1; s.rows[0].a"),
                    (twice, "s.rows[i].a = s.rows[i].a + 1; step(&s)"))
        self.assertEqual(lib.run("twice", dict(s=VALUE, i=0))["result"], 4)

    def test_unconstrained_callee_updates_are_not_assumed_unchanged(self):
        helper = "fn helper(s: &Box) -> r: bool\n changes s.rows[0].a\n post r"
        outer = """fn outer(s: &Box, x: u32) -> r: bool
 changes s.rows[0].a
 post s.rows[0].a == old(s.rows[0].a)"""
        self.rejects("UNKNOWN", build, TYPES, (helper, "true"), (outer, "helper(&s)"))

    def test_short_circuit_skips_write_and_propagated_failure_preserves_effect(self):
        spec = """fn clear(s: &Box, enabled: bool) -> r: bool
 changes s.rows[0].a
 post r == enabled
 post enabled => s.rows[0].a == 0
 post not enabled => s.rows[0].a == old(s.rows[0].a)"""
        lib = build(TYPES, (PUT, SET), (spec, "enabled and put(&s, 0, 0) == 0"))
        for active in (False, True):
            out = lib.run("clear", dict(s=VALUE, enabled=active))
            self.assertEqual(out["state"]["s"]["rows"][0]["a"], 0 if active else 2)
        helper = """fn partial(s: &Box) -> r: u32 ! Error
 changes s.rows[0].a
 post r is err(failed)
 post s.rows[0].a == 0"""
        outer = """fn forward(s: &Box, i: u32) -> r: u32 ! Error
 pre i == 0
 changes s.rows[i].a
 post r is err(failed)
 post s.rows[i].a == 0"""
        body = "s.rows[0].a = 0; err(failed)"
        call = "ok(try partial(&s))"
        lib = build(TYPES, (helper, body), (outer, call))
        out = lib.run("forward", dict(s=VALUE, i=0))
        self.assertEqual(out["result"], {"err": "failed"})
        self.assertEqual(out["state"]["s"]["rows"][0]["a"], 0)
        stronger = outer.replace("a == 0", "a == old(s.rows[i].a)")
        self.rejects("POSTCONDITION", build, TYPES, (helper, body), (stronger, call))

    def test_discovery_checks_effects_and_replays_gaps(self):
        lib = build(TYPES, (PUT, SET))
        self.assertEqual(lib.find(PUT.replace("box", "db"))[0]["status"], "compatible")
        narrow = PUT.replace(" changes box.rows[i].a\n", "")
        self.assertEqual(lib.find(narrow)[0]["gap"], "frame")
        mismatch = lib.find(PUT.replace("post box.rows[i].a == n", "post box.rows[i].a == 0"))[0]
        self.assertEqual(mismatch["gap"], "postcondition")
        self.assertNotEqual(mismatch["after"]["rows"][mismatch["inputs"]["i"]]["a"], 0)
        self.assertEqual(lib.find(PUT.replace(" pre n <= box.rows[i].b\n", ""))[0]["gap"], "precondition")

    def test_cli(self):
        args = ["domain", str(MANIFEST)]
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(args + ["--run", "rename", "--inputs", str(HERE / "rename.json")]), 0)
        self.assertEqual(json.loads(out.getvalue())["result"], {"ok": 8})
        with redirect_stderr(StringIO()) as err:
            self.assertEqual(main(args + ["--replace", "retitle", "--body", str(HERE / "retitle.bad.daj")]), 1)
        self.assertEqual(json.loads(err.getvalue())["code"], "FRAME")

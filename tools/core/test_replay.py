"""Concrete reference grids and offline replay/CLI regressions."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from daj import main
from replay import inspect, replay, probes
from materials import Kit


STATIC = set("max between mid divide first maximum search clamp locate sorting safeadd reverse "
             "last limit progress prefix clear backwards count lower".split())
SAMPLED = STATIC - {"clamp", "locate", "sorting", "safeadd", "reverse"}
HERE = Path(__file__).resolve().parent


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kit = Kit()

    def test_reference_grids_both_spellings(self):
        for style in ("rust", "original"):
            sampled = checked = 0
            for name in sorted(STATIC):
                with self.subTest(style=style, task=name):
                    task = self.kit.tasks[name]
                    row = inspect(task, name, self.kit.reference(name, style), style, execute=True)
                    self.assertNotIn("code", row, row)
                    expected = sum(1 for _ in probes(name))
                    self.assertEqual(row["examples"], expected)
                    self.assertEqual(row["stage"], "sampled" if name in SAMPLED else "checked")
                    sampled += row["stage"] == "sampled"
                    checked += row["stage"] == "checked"
            self.assertEqual((sampled, checked), (15, 5))

    def test_counterexamples_and_unsupported(self):
        tasks = self.kit.tasks
        for name, body, code in [
            ("mid", "{ (lo + hi) / 2 }", "OVERFLOW"),
            ("max", "{ a }", "POSTCONDITION"),
            ("max", "{ host_call(a) }", "NAME"),
        ]:
            row = inspect(tasks[name], name, tasks[name]["source"] + "\n" + body, "rust", execute=True)
            self.assertEqual(row["code"], code)
            self.assertGreaterEqual(row["line"], 1)
            self.assertGreaterEqual(row["column"], 1)
        for name in sorted(set(tasks) - STATIC):
            with self.subTest(task=name):
                row = inspect(tasks[name], name, self.kit.reference(name, "rust"), "rust", execute=True)
                expected = "ENGLISH" if tasks[name]["kind"] in {"audit", "explain"} else "UNSUPPORTED"
                self.assertEqual(row["code"], expected)
                self.assertEqual(row["examples"], 0)

    def test_replay_preserves_missing_and_reader_grades(self):
        items = [
            ("max", None, None, {"text": self.kit.reference("max", "rust")}),
            ("mid", None, None, {"error": "collection error"}),
            ("bounds", None, None, {"text": "English"}),
        ]
        grades = {0: {"syntax": "pass"}}
        with patch("replay.records", return_value=({"mode": "trial", "style": "rust"}, items, "hash")), \
             patch("replay.read_review", return_value=grades):
            rows = replay(self.kit, Path("unused-test-folder"), label="test", execute=True)
        self.assertEqual(rows[0]["grades"], grades[0])
        self.assertEqual([row.get("code") for row in rows], [None, "MISSING", "ENGLISH"])

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main([str(arg) for arg in args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_examples(self):
        examples = HERE / "examples"
        search, original = examples / "search.daj", examples / "search.original.daj"
        inputs = examples / "search.json"
        code, output, _ = self.cli("parse", search)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)[:2], ["module", ""])
        self.assertEqual(self.cli("check", search)[0], 0)
        self.assertEqual(self.cli("compare", search, original)[0], 0)
        for path, style in ((search, "rust"), (original, "original")):
            code, output, _ = self.cli("run", path, inputs, "--style", style)
            self.assertEqual(code, 0)
            self.assertIn(json.loads(output)["some"], (1, 2))
        code, output, _ = self.cli("run", examples / "sort.daj", examples / "sort.json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output), [1, 3, 3])
        code, _, error = self.cli("run", search, inputs, "--fuel", "0")
        self.assertEqual((code, json.loads(error)["code"]), (2, "FUEL"))

    def test_cli_json_and_source_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "bad.daj"
            inputs = Path(folder) / "bad.json"
            source.write_text("fn f() -> r: u32 {\n $\n}", encoding="utf-8")
            code, _, error = self.cli("parse", source)
            diagnostic = json.loads(error)
            self.assertEqual((code, diagnostic["code"], diagnostic["line"], diagnostic["column"]),
                             (1, "TOKEN", 2, 2))
            source.write_text("fn f(x: u32) -> r: u32 { x }", encoding="utf-8")
            inputs.write_text('{"x": 1, "x": 2}', encoding="utf-8")
            self.assertEqual(self.cli("run", source, inputs)[0], 2)


if __name__ == "__main__":
    unittest.main()

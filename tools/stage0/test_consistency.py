"""Synthetic consistency audit tests. No model or network is used."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collection
import consistency
from materials import Kit
from review import make_review


class Consistency(unittest.TestCase):
    def setUp(self):
        self.kit = Kit()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        output = contextlib.redirect_stdout(io.StringIO())
        self.stdout = output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def create(self, name, style, *, tasks=("mid",), repeats=1, answers=None, grades=None):
        folder = self.root / name
        collection.start(self.kit, folder, "prepare", style, tasks, "fixture", repeats=repeats)
        plan = collection.load(folder / "run.json")["plan"]
        for i, (task, repeat, _) in enumerate(plan, 1):
            answer = (answers or {}).get((task, repeat), "private synthetic answer")
            (folder / f"{i:04d}" / "answer.txt").write_bytes(answer.encode("utf-8"))
        make_review(self.kit, folder, "auto")
        path = folder / "auto" / "blind" / "ratings.json"
        sheet = collection.load(path)
        mapping = collection.load(folder / "auto" / "mapping.json")["mapping"]
        sheet["reviewer"] = "synthetic examiner"
        for alias, row in sheet["ratings"].items():
            task, repeat, _ = plan[mapping[alias]]
            for field in row:
                grade = (grades or {}).get((task, repeat, field), "P")
                row[field] = grade + " private synthetic evidence"
        path.write_text(json.dumps(sheet), encoding="utf-8")
        return folder, path

    def test_all_instances_adjusted_including_original_fail_and_unknown(self):
        first, p1 = self.create("a", "rust", repeats=2,
                                grades={("mid", 2, "syntax"): "F"})
        second, p2 = self.create("b", "rust",
                                 grades={("mid", 1, "syntax"): "U",
                                         ("mid", 1, "types"): "F"})
        third, p3 = self.create("c", "rust",
                                grades={("mid", 1, "types"): "F",
                                        ("mid", 1, "behaviour"): "P"})
        # The second independent disagreement is also adjusted in every copy.
        original_bytes = [path.read_bytes() for path in (p1, p2, p3)]
        result = consistency.audit(self.kit, [first, second, third])
        self.assertEqual(result["duplicate_groups"], 1)
        self.assertEqual(result["duplicate_instances"], 4)
        self.assertEqual(result["disputed_axes"], 2)
        by_axis = {row["axis"]: row for row in result["disputes"]}
        self.assertEqual(by_axis["syntax"]["instances"], 4)
        self.assertEqual(by_axis["syntax"]["runs"], dict(a=2, b=1, c=1))
        self.assertEqual(result["runs"]["a"]["raw"], dict(P=1, F=1, U=0))
        self.assertEqual(result["runs"]["a"]["adjusted"], dict(P=0, F=0, U=2))
        self.assertEqual(result["runs"]["b"]["adjusted"], dict(P=0, F=0, U=1))
        self.assertEqual(result["runs"]["c"]["adjusted_axes"]["types"], dict(P=0, F=0, U=1))
        with patch.object(consistency, "RUNS", self.root):
            self.assertEqual(consistency.main(["a", "b", "c"]), 1)
        report = self.stdout.getvalue()
        self.assertNotIn("private synthetic answer", report)
        self.assertNotIn("private synthetic evidence", report)
        self.assertIn("a (rust): 1/1/0 -> 0/0/2", report)
        self.assertEqual([path.read_bytes() for path in (p1, p2, p3)], original_bytes)

    def test_task_style_and_exact_response_boundaries(self):
        first, _ = self.create("a", "rust", tasks=("mid", "search"),
                               grades={("search", 1, "syntax"): "F"})
        second, _ = self.create("b", "original",
                                grades={("mid", 1, "syntax"): "F"})
        third, _ = self.create("c", "rust", answers={("mid", 1): "private synthetic answer "},
                               grades={("mid", 1, "syntax"): "F"})
        fourth, _ = self.create("d", "rust")
        result = consistency.audit(self.kit, [first, second, third, fourth])
        self.assertEqual(result["duplicate_groups"], 1)
        self.assertEqual(result["duplicate_instances"], 2)
        self.assertEqual(result["disputed_axes"], 0)
        with patch.object(consistency, "RUNS", self.root):
            self.assertEqual(consistency.main(["a", "b", "c", "d"]), 0)

    def test_keep_undisputed_failure(self):
        first, _ = self.create("a", "rust", repeats=2,
                               grades={("mid", 1, "types"): "F",
                                       ("mid", 2, "types"): "F",
                                       ("mid", 2, "syntax"): "F"})
        result = consistency.audit(self.kit, [first])
        self.assertEqual(result["disputed_axes"], 1)
        self.assertEqual(result["runs"]["a"]["adjusted"], dict(P=0, F=2, U=0))
        self.assertEqual(result["runs"]["a"]["adjusted_axes"]["syntax"], dict(P=0, F=0, U=2))

    def test_reject_calibration_incomplete_and_changed_review(self):
        first, path = self.create("a", "rust")
        practice = self.root / "practice"
        collection.start(self.kit, practice, "calibrate", "rust", [], "fixture")
        with self.assertRaisesRegex(ValueError, "non-practice"):
            consistency.audit(self.kit, [first, practice])
        with self.assertRaisesRegex(ValueError, "distinct run names"):
            consistency.audit(self.kit, [first, first])
        answer = first / "0001" / "answer.txt"
        original = answer.read_bytes()
        answer.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "empty manual"):
            consistency.audit(self.kit, [first])
        answer.write_bytes(b"changed text")
        with self.assertRaisesRegex(ValueError, "record changed"):
            consistency.audit(self.kit, [first])
        answer.write_bytes(original)
        sheet = collection.load(path)
        sheet["ratings"].clear()
        path.write_text(json.dumps(sheet), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "review IDs"):
            consistency.audit(self.kit, [first])


if __name__ == "__main__":
    unittest.main()

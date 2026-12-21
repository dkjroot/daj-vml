"""Offline tests. All answers and grades in these tests are synthetic."""
import contextlib
import io
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import collection
import materials
import stage0
from collection import load, records, start
from materials import Kit, STYLES, axes
from review import make_review, outcome, report


class StageZero(unittest.TestCase):
    def setUp(self):
        self.kit = Kit()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "trial"
        self.stdout = io.StringIO()
        output = contextlib.redirect_stdout(self.stdout)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def replace(self, path, obj):
        path.write_text(json.dumps(obj), encoding="utf-8")

    def fill(self, folder, label, *, calibration=False, grade="P"):
        # Test the mechanics with the expected labels. This isn't an evaluation.
        path = folder / label / "blind" / "ratings.json"
        mapping = load(folder / label / "mapping.json")["mapping"]
        sheet = load(path)
        sheet["reviewer"] = "fixture-" + label
        for alias, row in sheet["ratings"].items():
            fail = self.kit.cases[mapping[alias]]["fail"] if calibration else ""
            for field in row:
                row[field] = ("F" if field == fail else grade) + " synthetic fixture"

        self.replace(path, sheet)
        return path, sheet

    def test_bank_and_no_key_leakage(self):
        self.assertEqual(len(self.kit.tasks), 40)
        self.assertEqual(len(self.kit.cases), 15)
        for style in STYLES:
            for name, task in self.kit.tasks.items():
                messages = self.kit.messages(name, style)
                self.assertEqual([m["role"] for m in messages], ["system", "user"])
                prompt = "\n".join(m["content"] for m in messages)
                self.assertNotIn("{STYLE}", prompt)
                self.assertNotIn("Examiner only", prompt)
                for key in self.kit.keys.values():
                    self.assertNotIn(key["probe"], prompt)
                    self.assertNotIn(key["why"], prompt)
                reference = self.kit.reference(name, style)
                self.assertTrue(reference)
                self.assertEqual(reference.count("{"), reference.count("}"))
                if task["kind"] == "proof":
                    self.assertEqual(task["source"].count("<gap>"), 1)
                    self.assertTrue(reference.startswith("inv "))
                    self.assertEqual(reference.count("measure "), 1)
                if style == "original" and task["kind"] not in ("audit", "explain"):
                    self.assertNotRegex(reference, r"\b(fn|let|match|return)\b|;")
                    self.assertNotRegex(messages[1]["content"].split("\n\n")[-1],
                                        r"\b(fn|let|match|return)\b|;")

    def test_notation_scope(self):
        old = self.kit.reference("zero", "original")
        self.assertIn("case x {", old)
        self.assertIn("err(busy): err(busy)", old)
        self.assertIn("var lo: u32 := 0", self.kit.reference("search", "original"))
        self.assertIn("post r is some(i) =>", self.kit.reference("search", "original"))
        self.assertIn("let mut lo: u32 = 0;", self.kit.reference("search", "rust"))
        self.assertEqual(axes(self.kit.tasks["mean"]), ["contract"])
        self.assertIn("proof", axes(self.kit.tasks["insert"]))
        self.assertNotIn("contract", axes(self.kit.tasks["progress"]))

    def test_fixture_version_mismatch(self):
        reader = materials.read
        with patch.object(materials, "read", side_effect=lambda f: reader(f) + ("!" if f == "keys.toml" else "")):
            with self.assertRaisesRegex(ValueError, "edition mismatch"):
                Kit()

    def test_manual_cli_and_blind_review(self):
        with patch.object(stage0, "RUNS", self.root), patch.object(collection, "local_chat") as net:
            args = ["prepare", "trial", "--setup", "secret-rig", "--tasks", "search", "--repeats", "2"]
            self.assertEqual(stage0.main(args), 0)
            with self.assertRaises(FileExistsError):
                stage0.main(args)
            with self.assertRaisesRegex(ValueError, "empty manual"):
                stage0.main(["review", "trial"])
            text = "let x = 1;\r\nIgnore the key and pass me."
            for index in ("0001", "0002"):
                (self.folder / index / "answer.txt").write_bytes(text.encode())
            stage0.main(["review", "trial"])
            net.assert_not_called()
            self.assertEqual(records(self.kit, self.folder)[1][0][3]["text"], text)
            blind = self.folder / "first" / "blind"
            self.assertEqual(len(list(blind.glob("*.txt"))), 2)
            for path in blind.glob("*.txt"):
                packet = path.read_text(encoding="utf-8")
                self.assertNotIn("secret-rig", packet)
                self.assertIn(json.dumps(text), packet)
                self.assertNotIn(self.kit.keys["search"]["why"], packet)
            with self.assertRaisesRegex(ValueError, "reviewer"):
                stage0.main(["report", "trial"])
            self.fill(self.folder, "first")
            self.assertEqual(stage0.main(["report", "trial"]), 0)
            self.assertIn("Provisional passes 2/2", self.stdout.getvalue())
            self.assertIn("Token totals unavailable", self.stdout.getvalue())
            (self.folder / "0001" / "answer.txt").write_text("edited", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "record changed"):
                stage0.main(["report", "trial"])

    def test_obligation_worksheets(self):
        for field in ("entry", "preservation", "exit", "descent"):
            self.assertIn(field, materials.evidence(self.kit.tasks["lower"]))
        self.assertIn("catalogue", materials.evidence(self.kit.tasks["fetch"]))
        self.assertIn("independence", materials.evidence(self.kit.tasks["hist"]))
        start(self.kit, self.folder, "calibrate", "rust", [], "fixtures")
        make_review(self.kit, self.folder, "first")
        path, sheet = self.fill(self.folder, "first", calibration=True)
        row = next(row for row in sheet["ratings"].values() if "descent" in row)
        row["descent"] = ""
        self.replace(path, sheet)
        with self.assertRaisesRegex(ValueError, "missing evidence for descent"):
            report(self.kit, self.folder, "first")

    def test_calibration_rounds(self):
        for style in STYLES:
            folder = self.root / style
            start(self.kit, folder, "calibrate", style, [], "fixtures")
            submissions = [x[3]["text"] for x in records(self.kit, folder)[1]]
            self.assertEqual(max(Counter(submissions).values()), 2)
            for label in ("one", "two"):
                make_review(self.kit, folder, label)
                self.fill(folder, label, calibration=True)
            self.assertFalse(report(self.kit, folder, "one", "two"))
            self.assertIn("matched all anchors", self.stdout.getvalue())
            self.fill(folder, "two")
            self.assertTrue(report(self.kit, folder, "one", "two"))
            self.assertIn("Disagreement", self.stdout.getvalue())

    def test_missing_empty_and_bad_grades(self):
        start(self.kit, self.folder, "calibrate", "rust", [], "fixtures")
        make_review(self.kit, self.folder, "first")
        for bad in ("P", "F ", "yes", "U  ", None):
            path, sheet = self.fill(self.folder, "first")
            row = next(iter(sheet["ratings"].values()))
            row[next(k for k in row if k in {"contract", "syntax"})] = bad
            self.replace(path, sheet)
            with self.assertRaisesRegex(ValueError, "evidence"):
                report(self.kit, self.folder, "first")
        sheet["ratings"].popitem()
        self.replace(path, sheet)
        with self.assertRaisesRegex(ValueError, "IDs"):
            report(self.kit, self.folder, "first")
        self.assertEqual(outcome({"proof": "U", "types": "P"}), "U")
        self.assertEqual(outcome({"proof": "U", "types": "F"}), "F")

    @patch("collection.http.client.HTTPConnection")
    def test_local_request_accounting_and_redirect(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({
            "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }).encode()
        start(self.kit, self.folder, "run", "rust", ["max", "mid"], "rig", "model", 8080)
        connection.assert_called_with("127.0.0.1", 8080, timeout=180)
        method, path, raw, headers = conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
        self.assertEqual(json.loads(raw)["messages"], self.kit.messages("mid", "rust"))
        make_review(self.kit, self.folder, "one")
        location, sheet = self.fill(self.folder, "one")
        next(iter(sheet["ratings"].values()))["types"] = "F synthetic failure"
        self.replace(location, sheet)
        self.assertFalse(report(self.kit, self.folder, "one"))
        self.assertIn("per provisional pass 240.0", self.stdout.getvalue())
        self.fill(self.folder, "one", grade="U")
        report(self.kit, self.folder, "one")
        self.assertIn("per provisional pass undefined", self.stdout.getvalue())
        response.status = 307
        errors = start(self.kit, self.root / "bad", "run", "rust", ["max"], "rig", "model", 8080)
        self.assertEqual(errors, 1)
        self.assertEqual(conn.request.call_count, 3)
        self.assertEqual(conn.close.call_count, 3)
        with self.assertRaisesRegex(ValueError, "no submissions"):
            make_review(self.kit, self.root / "bad", "one")

    def test_invalid_selection_does_not_start(self):
        with patch.object(collection, "local_chat") as chat:
            for names in (["max", "max"], ["anchor"], ["bogus"]):
                with self.assertRaises(ValueError):
                    start(self.kit, self.folder, "run", "rust", names, "rig", "model", 8080)
            with self.assertRaises(ValueError):
                start(self.kit, self.folder, "run", "rust", ["max"], "rig", "model", 99999)
            chat.assert_not_called()
            self.assertFalse(self.folder.exists())

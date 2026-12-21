"""Synthetic paired-comparison fixtures. No model or network is used."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import collection
import paired
from materials import Kit, axes
from review import make_review


class Paired(unittest.TestCase):
    def setUp(self):
        self.kit = Kit()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        output = contextlib.redirect_stdout(io.StringIO())
        self.stdout = output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def create(self, style, *, names=("mid", "search"), repeats=1,
               grades=None, setup="rig", cap=1024, user_model="writer",
               served="writer-version", truncated=False, tokens=(20, 10)):
        folder = self.root / style
        result = dict(text="synthetic answer", finish="length" if truncated else "stop",
                      tokens=list(tokens) if tokens is not None else None, served=served)
        with patch.object(collection, "local_chat", return_value=result):
            collection.start(self.kit, folder, "run", style, names, setup,
                             user_model, 8080, cap=cap, repeats=repeats)
        self.review(folder, grades or {})
        return folder

    def review(self, folder, grades):
        make_review(self.kit, folder, "auto")
        manifest = collection.load(folder / "run.json")
        mapping = collection.load(folder / "auto" / "mapping.json")["mapping"]
        path = folder / "auto" / "blind" / "ratings.json"
        sheet = collection.load(path)
        sheet["reviewer"] = "fixture"
        for alias, row in sheet["ratings"].items():
            name, repeat, _ = manifest["plan"][mapping[alias]]
            grade = grades.get((name, repeat), "P")
            for field in row:
                row[field] = (grade if field in axes(self.kit.tasks[name]) else "P") + " fixture"
        self.replace(path, sheet)

    def replace(self, path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_pairs_join_by_task_and_repeat_and_preserve_unknown(self):
        rust = self.create("rust", repeats=2, grades={("search", 1): "U",
                                                        ("mid", 2): "F"}, truncated=True)
        orig = self.create("original", names=("search", "mid"), repeats=2,
                           grades={("search", 2): "U"}, tokens=None)
        result = paired.compare(self.kit, orig, rust)
        self.assertEqual(result["by_task"]["search"]["U/P"], 1)
        self.assertEqual(result["by_task"]["search"]["P/U"], 1)
        self.assertEqual(result["by_task"]["mid"]["F/P"], 1)
        self.assertEqual(result["outcomes"]["P/P"], 1)
        self.assertEqual(result["by_style"]["rust"]["outcomes"], dict(P=2, F=1, U=1))
        self.assertEqual(result["by_style"]["original"]["outcomes"], dict(P=3, F=0, U=1))
        self.assertEqual(result["by_axis"]["syntax"]["rust"], dict(P=2, F=1, U=1))
        self.assertEqual(result["by_style"]["rust"]["total_tokens"], 120)
        self.assertEqual(result["by_style"]["rust"]["tokens_per_pass"], 60)
        self.assertIsNone(result["by_style"]["original"]["total_tokens"])
        self.assertEqual(result["by_style"]["rust"]["truncated"], 4)
        self.assertIsNotNone(result["by_style"]["rust"]["mean_seconds"])
        self.assertEqual(result["pairs"][0]["rust"]["tokens"], [20, 10])
        with patch.object(paired, "RUNS", self.root):
            self.assertEqual(paired.main(["rust", "original"]), 0)
        report = self.stdout.getvalue()
        self.assertIn("U/P 1", report)
        self.assertIn("token-limit stops 4", report)
        self.assertIn("unavailable", report)

    def test_incomplete_or_changed_records_and_reviews(self):
        rust = self.create("rust")
        orig = self.create("original")
        response = orig / "0002" / "response.json"
        previous = collection.load(response)
        self.replace(response, {"error": "fixture", "tokens": None})
        with self.assertRaisesRegex(ValueError, "incomplete collection"):
            paired.compare(self.kit, rust, orig)
        self.replace(response, {**previous, "text": "changed answer"})
        with self.assertRaisesRegex(ValueError, "record changed"):
            paired.compare(self.kit, rust, orig)
        self.replace(response, previous)
        path = orig / "auto" / "blind" / "ratings.json"
        sheet = collection.load(path)
        sheet["ratings"].popitem()
        self.replace(path, sheet)
        with self.assertRaisesRegex(ValueError, "review IDs"):
            paired.compare(self.kit, rust, orig)

    def test_different_settings_and_plans(self):
        rust = self.create("rust", names=("mid",))
        orig = self.create("original", cap=4096)
        with self.assertRaisesRegex(ValueError, "cap"):
            paired.compare(self.kit, rust, orig)
        manifest = orig / "run.json"
        data = collection.load(manifest)
        data["cap"] = 1024
        self.replace(manifest, data)
        with self.assertRaisesRegex(ValueError, "request settings changed"):
            paired.compare(self.kit, rust, orig)

    def test_style_task_and_model_mismatch(self):
        rust = self.create("rust")
        orig = self.create("original", names=("mid",))
        with self.assertRaisesRegex(ValueError, "task IDs"):
            paired.compare(self.kit, rust, orig)
        with self.assertRaisesRegex(ValueError, "one rust"):
            paired.compare(self.kit, rust, rust)
        practice = self.root / "practice"
        collection.start(self.kit, practice, "calibrate", "rust", [], "fixture")
        with self.assertRaisesRegex(ValueError, "non-practice"):
            paired.compare(self.kit, practice, orig)
        folder = self.root / "second"
        orig.rename(folder)
        orig = self.create("original", served="different-version")
        with self.assertRaisesRegex(ValueError, "served writer"):
            paired.compare(self.kit, rust, orig)

    def test_hosted_collection_with_truncated_empty_answer(self):
        for style in ("rust", "original"):
            writer = Mock()
            writer.payload.side_effect = lambda messages, cap: dict(
                instructions=messages[0]["content"], input=messages[1]["content"],
                max_output_tokens=cap, reasoning={"effort": "low"})
            writer.send.return_value = dict(text="", tokens=[20, 10], finish="length",
                                            served="writer-version")
            folder = self.root / style
            collection.start(self.kit, folder, "hosted", style, ["mid"], "fixture",
                             model="writer", temperature=None, writer=writer)
            self.review(folder, {("mid", 1): "U"})
        result = paired.compare(self.kit, self.root / "rust", self.root / "original")
        self.assertEqual(result["outcomes"]["U/U"], 1)
        self.assertEqual(result["by_style"]["rust"]["truncated"], 1)


if __name__ == "__main__":
    unittest.main()

"""Exercise independent reviews offline. Synthetic judgements never leave the test."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import examiner
import stage0
from collection import load, start
from materials import Kit, STYLES, axes, evidence
from review import packet


class IndependentReview(unittest.TestCase):
    def setUp(self):
        self.kit = Kit()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))
        self.enterContext(patch.object(stage0, "RUNS", self.root))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-only"}))
        self.https = self.enterContext(patch("examiner.http.client.HTTPSConnection"))
        self.local = self.enterContext(patch("examiner.local_chat"))
        self.local.side_effect = self.grade
        self.args = ["--port", "8000", "--model", "reader"]
        self.cal = self.root / "practice"
        self.trial = self.root / "pilot"

    def prepare(self, style="rust"):
        stage0.main(["calibrate", "practice"])
        start(self.kit, self.trial, "prepare", style, ["mid"], "writer metadata")
        (self.trial / "0001/answer.txt").write_text("sample text", encoding="utf-8")

    def grade(self, port, request, timeout):
        # The fake grader sees fixture labels through the test harness ONLY.
        self.assertEqual(port, 8000)
        self.assertEqual(len(request["messages"]), 2)
        text = request["messages"][1]["content"]
        self.assertNotIn("writer metadata", text)
        self.assertNotIn("fixture-only", text)
        template = json.loads(text.split("Template: ")[-1])
        fail = ""
        if "sample text" not in text:
            alias = text.splitlines()[0].split()[-1]
            index = load(self.cal / "auto/mapping.json")["mapping"][alias]
            fail = self.kit.cases[index]["fail"]
        row = {key: ("F " if key == fail else "P ") + "mock evidence" for key in template}
        return dict(text=json.dumps(row), served="reader", tokens=[10, 4], finish="stop")

    def test_cards_and_all_imported_signatures(self):
        for style in STYLES:
            rust = style == "rust"
            card = self.kit.cards[style]
            for spelling in (["let x = e;", "let x: u32 = e;", "let mut x = e;", "let mut x: u32 = e;"]
                             if rust else ["x := e", "x: u32 := e", "var x := e", "var x: u32 := e"]):
                self.assertIn(spelling, card)
            prefix = "fn " if rust else ""
            question = self.kit.messages("lookup", style)[1]["content"]
            self.assertIn("\n" + prefix + "twice(x: u32) -> r: u32\n  pre x <= 100\n  post r == x + x", question)
            for name, task in self.kit.tasks.items():
                if task["kind"] == "reuse":
                    question = self.kit.messages(name, style)[1]["content"]
                    self.assertGreaterEqual(question.count(" -> r: "), 2)
                    if not rust:
                        self.assertNotIn("fn ", question)

    def test_all_packets_withhold_key_and_metadata(self):
        for style in STYLES:
            for name in [*self.kit.tasks, *self.kit.practice]:
                task, key = self.kit.lookup(name)
                answer = {"text": "candidate only", "served": "SECRET-WRITER"}
                text = packet(self.kit, style, name, answer, "abc")
                for forbidden in ("SECRET-WRITER", "Examiner only", key["why"], key["probe"],
                                  "One admissible answer", "Read the key"):
                    self.assertNotIn(forbidden, text)
                self.assertIn(self.kit.messages(name, style)[1]["content"], text)
                self.assertEqual(set(json.loads(text.split("Template: ")[-1])),
                                 set(axes(task) + evidence(task)))

    def test_isolated_requests_and_passed_calibration(self):
        self.prepare()
        self.assertEqual(stage0.main(["examine", "practice", *self.args]), 0)
        self.assertIn("64/64", self.output.getvalue())
        self.assertEqual(stage0.main(["examine", "pilot", *self.args, "--calibration", "practice"]), 0)
        self.assertEqual(self.local.call_count, 16)
        self.https.assert_not_called()
        self.assertEqual(load(self.cal / "auto/examiner.json")["tokens"], [150, 60])
        self.assertIn("Provisional passes 1/1", self.output.getvalue())
        with self.assertRaises(FileExistsError):
            stage0.main(["examine", "practice", *self.args])
        self.assertEqual(self.local.call_count, 16)

    def test_calibration_must_match_settings_and_notation(self):
        self.prepare("original")
        stage0.main(["examine", "practice", *self.args])
        with self.assertRaisesRegex(ValueError, "settings"):
            stage0.main(["examine", "pilot", *self.args, "--calibration", "practice"])
        self.assertEqual(self.local.call_count, 15)

    def test_failed_calibration_blocks_grading(self):
        self.prepare()

        def wrong(*args):
            reply = self.grade(*args)
            reply["text"] = reply["text"].replace("F mock", "P mock")
            return reply

        self.local.side_effect = wrong
        self.assertEqual(stage0.main(["examine", "practice", *self.args]), 1)
        with self.assertRaisesRegex(ValueError, "has not passed"):
            stage0.main(["examine", "pilot", *self.args, "--calibration", "practice"])
        self.assertEqual(self.local.call_count, 15)

    def test_no_remote_call_on_bad_authorisation_or_self_review(self):
        self.prepare()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            stage0.main(["examine", "practice"])
        for options in (["--send-to-astra"], ["--send-to-astra", "--max-calls", "14"]):
            with self.assertRaises(ValueError):
                stage0.main(["examine", "practice", *options])
        with self.assertRaisesRegex(ValueError, "supply --calibration"):
            stage0.main(["examine", "pilot", "--send-to-astra", "--max-calls", "1"])
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}), self.assertRaisesRegex(ValueError, "API_KEY"):
            stage0.main(["examine", "practice", "--send-to-astra", "--max-calls", "15"])
        with patch("collection.local_chat", return_value={"text": "ok", "served": "reader"}):
            start(self.kit, self.root / "same", "run", "rust", ["max"], "rig", "alias", 99)
        with self.assertRaisesRegex(ValueError, "different examiner"):
            stage0.main(["examine", "same", *self.args, "--calibration", "practice"])
        self.https.assert_not_called()
        self.local.assert_not_called()

    def test_astra_protocol_and_no_credentials_in_files(self):
        self.prepare()
        conn = self.https.return_value
        response = conn.getresponse.return_value
        response.status = 200

        def reply(limit):
            method, path, body, headers = conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/v1/responses"))
            self.assertEqual(headers["Authorization"], "Bearer fixture-only")
            req = json.loads(body)
            self.assertFalse(req["store"])
            self.assertFalse(req["tools"])
            self.assertNotIn("previous_response_id", req)
            self.assertNotIn("conversation", req)
            self.assertTrue(req["text"]["format"]["strict"])
            row = self.grade(8000, {"messages": [{}, {"content": req["input"]}]}, 1)
            return json.dumps({"status": "completed", "model": examiner.ASTRA,
                               "usage": {"input_tokens": 12, "output_tokens": 7},
                               "output": [{"type": "reasoning"}, {"type": "message",
                                           "content": [{"type": "output_text", "text": row["text"]}]}]}).encode()
        response.read.side_effect = reply
        self.assertEqual(stage0.main(["examine", "practice", "--send-to-astra", "--max-calls", "15"]), 0)
        self.assertEqual(self.https.call_count, 15)
        self.https.assert_called_with("api.openai.com", timeout=180)
        self.assertEqual(load(self.cal / "auto/examiner.json")["tokens"], [180, 105])
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"fixture-only", path.read_bytes())

    def test_stop_on_redirect_or_invalid_reply(self):
        self.prepare()
        conn = self.https.return_value
        conn.getresponse.return_value.status = 307
        with self.assertRaisesRegex(ValueError, "307"):
            stage0.main(["examine", "practice", "--send-to-astra", "--max-calls", "15"])
        self.assertEqual(conn.request.call_count, 1)
        conn.close.assert_called_once()
        self.assertFalse((self.cal / "auto/examiner.json").exists())
        stage0.main(["calibrate", "bad"])
        self.local.side_effect = None
        self.local.return_value = dict(text='{"a":"P x","a":"F x"}', finish="stop", served="test")
        with self.assertRaisesRegex(ValueError, "Stopped after 1"):
            stage0.main(["examine", "bad", *self.args])
        self.assertFalse((self.root / "bad/auto/examiner.json").exists())

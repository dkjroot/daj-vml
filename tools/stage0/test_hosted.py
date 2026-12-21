"""Offline writer regression tests. No model or secrets required."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import hosted
from collection import load, records
from materials import Kit


class Writers(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.enterContext(patch.object(hosted, "RUNS", self.root))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-oa",
                                                   "GEMINI_API_KEY": "fixture-gg"}))
        self.connect = self.enterContext(patch("hosted.http.client.HTTPSConnection"))
        self.reply = self.connect.return_value.getresponse.return_value
        self.reply.status = 200
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.args = ["trial", "--style", "rust", "--send-to", "openai", "--model",
                     "gpt-6-luna", "--max-calls", "1", "--tasks", "mid"]

    def check_request(self, host, secret):
        self.connect.assert_called_once_with(host, timeout=180)
        method, path, body, headers = self.connect.return_value.request.call_args.args
        self.assertEqual(method, "POST")
        self.assertIn(secret, str(headers))
        self.assertNotIn("fixture-", body + path + self.out.getvalue())
        for file in self.root.rglob("*.json"):
            self.assertNotIn("fixture-", file.read_text(encoding="utf-8"))
        manifest, items, _ = records(Kit(), self.root / "trial")
        self.assertEqual(manifest["mode"], "hosted")
        self.assertIsNone(manifest["temperature"])
        request, result = items[0][2:]
        self.assertEqual(json.loads(body), request["provider_request"])
        self.assertEqual(result["tokens"], [110, 70])
        return json.loads(body), result

    def test_openai(self):
        self.reply.read.return_value = json.dumps({
            "model": "gpt-6-luna", "status": "completed",
            "output": [{"type": "reasoning"}, {"type": "message", "content": [
                {"type": "output_text", "text": "  exact\n"}]}],
            "usage": {"input_tokens": 110, "output_tokens": 70,
                      "output_tokens_details": {"reasoning_tokens": 5}}})
        self.assertEqual(hosted.main(self.args), 0)
        payload, answer = self.check_request("api.openai.com", "fixture-oa")
        self.assertEqual(payload["tools"], [])
        self.assertFalse(payload["store"])
        self.assertEqual(answer["text"], "  exact\n")
        self.assertEqual(answer["reasoning"], 5)
        self.assertEqual(payload["input"], Kit().messages("mid", "rust")[1]["content"])

    def test_gemini(self):
        self.args[4] = "gemini"
        self.args[6] = "gemini-3.8-flash"
        self.reply.read.return_value = json.dumps({
            "modelVersion": "gemini-3.8-flash", "candidates": [
                {"finishReason": "MAX_TOKENS", "content": {"parts": [
                    {"thought": True, "text": "omit"}, {"text": "part"}]}}],
            "usageMetadata": {"totalTokenCount": 180, "promptTokenCount": 110,
                              "thoughtsTokenCount": 15}})
        self.assertEqual(hosted.main(self.args), 0)
        payload, answer = self.check_request("generativelanguage.googleapis.com", "fixture-gg")
        self.assertEqual(payload["generationConfig"]["maxOutputTokens"], 2048)
        self.assertEqual(answer["text"], "part")
        self.assertEqual(answer["finish"], "length")
        self.assertEqual(answer["reasoning"], 15)

    def test_preflight(self):
        with self.assertRaises(ValueError):
            hosted.main(self.args + ["search"])
        self.args[4] = "gemini"
        with self.assertRaises(ValueError):
            hosted.main(self.args)
        self.connect.assert_not_called()
        self.assertFalse((self.root / "trial").exists())

    def test_stop_on_first_error(self):
        self.reply.status = 307
        self.args[8] = "2"
        self.assertEqual(hosted.main(self.args + ["search"]), 1)
        self.connect.assert_called_once()
        self.reply.read.assert_not_called()
        self.assertEqual(load(self.root / "trial/0001/response.json")["error"], "hosted writer HTTP 307")
        self.assertFalse((self.root / "trial/0002").exists())

    def test_length_without_visible_text(self):
        answer = hosted.openai_result({"model": "test", "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"}, "output": [],
            "usage": {"input_tokens": 12, "output_tokens": 55}})
        self.assertEqual((answer["finish"], answer["text"]), ("length", ""))

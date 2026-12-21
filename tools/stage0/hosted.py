"""Explicit, bounded Stage 0 writer calls. Only the kit's messages leave the machine."""
import argparse
import http.client
import json
import os
import sys

from collection import RUNS, parse_json, start
from materials import Kit, STYLES
from stage0 import label

MODELS = {
    "openai": ("gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol"),
    "gemini": ("gemini-3.5-flash-lite", "gemini-3.8-flash"),
}


class Writer:
    def __init__(self, provider, model):
        if model not in MODELS[provider]:
            raise ValueError("model does not match destination")
        self.provider = provider
        self.model = model
        self.key_name = provider.upper() + "_API_KEY"
        if not os.getenv(self.key_name, "").strip():
            raise ValueError("missing " + self.key_name)

    def payload(self, messages, cap):
        system, task = (message["content"] for message in messages)
        if self.provider == "openai":
            return dict(model=self.model, store=False, tools=[], instructions=system,
                        input=task, reasoning={"effort": "low"}, max_output_tokens=cap)
        return {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": task}]}],
            "generationConfig": {"maxOutputTokens": cap, "thinkingConfig": {"thinkingLevel": "LOW"}},
        }

    def send(self, payload, timeout):
        key = os.environ[self.key_name]
        headers = {"Content-Type": "application/json"}
        if self.provider == "openai":
            host, path = "api.openai.com", "/v1/responses"
            headers["Authorization"] = "Bearer " + key
        else:
            host = "generativelanguage.googleapis.com"
            path = f"/v1beta/models/{self.model}:generateContent"
            headers["x-goog-api-key"] = key
        conn = http.client.HTTPSConnection(host, timeout=timeout)
        try:
            conn.request("POST", path, json.dumps(payload), headers)
            res = conn.getresponse()
            if res.status != 200:
                raise ValueError(f"hosted writer HTTP {res.status}")
            body = res.read(8_388_609)
            if len(body) > 8_388_608:
                raise ValueError("response too large")
            data = parse_json(body)
        finally:
            conn.close()
        if self.provider == "openai":
            return openai_result(data)
        return gemini_result(data)


def openai_result(data):
    usage = data["usage"]
    if data["status"] == "incomplete" and data["incomplete_details"]["reason"] == "max_output_tokens":
        finish = "length"
    elif data["status"] == "completed":
        finish = "stop"
    else:
        raise ValueError("incomplete request")
    parts = [p for item in data["output"] if item["type"] == "message" for p in item["content"]]
    if any(p["type"] != "output_text" for p in parts):
        raise ValueError("expected plain text")
    return result("".join(p["text"] for p in parts), finish, data["model"],
                  usage["input_tokens"], usage["output_tokens"],
                  usage.get("input_tokens_details", {}).get("cached_tokens", 0),
                  usage.get("output_tokens_details", {}).get("reasoning_tokens", 0))


def gemini_result(data):
    candidate, = data["candidates"]
    finish = {"STOP": "stop", "MAX_TOKENS": "length"}[candidate["finishReason"]]
    usage = data["usageMetadata"]
    parts = candidate.get("content", {}).get("parts", [])
    return result("".join(p["text"] for p in parts if not p.get("thought")), finish,
                  data["modelVersion"], usage["promptTokenCount"],
                  usage["totalTokenCount"] - usage["promptTokenCount"],
                  usage.get("cachedContentTokenCount", 0), usage.get("thoughtsTokenCount", 0))


def result(text, finish, model, inputs, outputs, cached, reasoning):
    if not text.strip() and finish != "length":
        raise ValueError("empty answer")
    if any(type(n) is not int or n < 0 for n in (inputs, outputs, cached, reasoning)):
        raise ValueError("invalid usage")
    return dict(text=text, finish=finish, served=model, tokens=[inputs, outputs],
                cached=cached, reasoning=reasoning)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("name", type=label)
    p.add_argument("--send-to", required=True, choices=MODELS)
    p.add_argument("--model", required=True, choices=sum(MODELS.values(), ()))
    p.add_argument("--max-calls", type=int, required=True)
    p.add_argument("--style", choices=STYLES, required=True)
    p.add_argument("--tasks", nargs="+", required=True)
    p.add_argument("--cap", type=int, default=2048)
    args = p.parse_args(argv)
    if len(args.tasks) > args.max_calls or not 1 <= args.cap <= 8192:
        raise ValueError("check the request count and output cap")
    writer = Writer(args.send_to, args.model)
    return int(bool(start(Kit(), RUNS / args.name, "hosted", args.style, args.tasks,
                          args.send_to + " low reasoning, default sampling",
                          model=args.model, cap=args.cap, temperature=None, writer=writer)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError) as exc:
        sys.exit(f"Stage 0: {exc}")

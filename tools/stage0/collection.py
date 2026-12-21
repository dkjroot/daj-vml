"""Persist Stage 0 attempts. Local chat never uses proxies, redirects or credentials."""
import http.client
import json
import math
import time
from datetime import datetime, timezone

from materials import EDITION, HERE, digest, render

RUNS = HERE / ".runs"


def save(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def load(path):
    return parse_json(path.read_text(encoding="utf-8"))


def parse_json(text):
    def distinct(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    return json.loads(text, object_pairs_hook=distinct)


def local_chat(port, request, timeout):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("expected a local TCP port")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps(request),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"local server returned HTTP {response.status}")
        body = response.read(8_388_609)
        if len(body) > 8_388_608:
            raise ValueError("local response exceeds 8 MiB")
        data = json.loads(body)
        choice = data["choices"][0]
        answer = choice["message"]["content"]
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("missing text")
        finish = choice.get("finish_reason")
        usage = data.get("usage") or {}
        counts = [usage.get(k) for k in ("prompt_tokens", "completion_tokens")]
        if any(type(n) is not int or n < 0 for n in counts):
            counts = None
        return dict(text=answer, finish=finish, tokens=counts, served=data.get("model"))
    finally:
        conn.close()


def start(kit, folder, mode, style, names, setup, model=None, port=None,
          cap=1024, temperature=0.0, repeats=1, timeout=180, *, writer=None):
    if (mode == "hosted") != (writer is not None):
        raise ValueError("hosted mode requires an explicit writer")
    if writer is None and (not math.isfinite(temperature) or not 0 <= temperature <= 2):
        raise ValueError("temperature outside 0..2")
    if min(cap, repeats, timeout) < 1 or not setup.strip():
        raise ValueError("provide setup and positive limits")
    if mode != "calibrate":
        if not names or len(set(names)) != len(names) or set(names) - kit.tasks.keys():
            raise ValueError("use distinct task IDs from list")
        plan = [(name, i, None) for i in range(1, repeats + 1) for name in names]
    else:
        plan = [(case["task"], 1, i) for i, case in enumerate(kit.cases)]
    if mode == "run" and (not model or not model.strip() or not port or not 1 <= port <= 65535):
        raise ValueError("run needs a model and local port")
    manifest = dict(edition=EDITION, kit=kit.identity, mode=mode, style=style,
                    setup=setup, model=model, port=port, cap=cap, temperature=temperature,
                    timeout=timeout, started=datetime.now(timezone.utc).isoformat(),
                    plan=plan)
    folder.mkdir(parents=True, exist_ok=False)
    save(folder / "run.json", manifest)
    failures = 0
    for i, (name, repeat, case) in enumerate(plan, 1):
        item = folder / f"{i:04d}"
        item.mkdir()
        request = dict(messages=kit.messages(name, style), temperature=temperature,
                       max_tokens=cap, model=model, stream=False)
        if writer:
            request["provider_request"] = writer.payload(request["messages"], cap)
        save(item / "request.json", request)
        if mode == "prepare":
            (item / "answer.txt").touch()
            continue
        if mode == "calibrate":
            text = kit.cases[case]["submission"]
            if kit.practice[name]["kind"] not in ("audit", "explain"):
                text = render(text, style)
            result = dict(text=text, finish="fixture", tokens=None)
        else:
            before = time.monotonic()
            try:
                if writer:
                    result = writer.send(request["provider_request"], timeout)
                else:
                    result = local_chat(port, request, timeout)
            except (OSError, http.client.HTTPException, ValueError, TypeError,
                    KeyError, IndexError, AttributeError) as exc:
                # Never echo arbitrary server output or model text to the console.
                reason = type(exc).__name__
                if str(exc).startswith(("local server returned HTTP ", "hosted writer HTTP ")):
                    reason = str(exc)
                result = dict(error=reason, tokens=None)
                print(f"{name} attempt {repeat}: {reason}")
                failures += 1
            result["seconds"] = round(time.monotonic() - before, 3)
        save(item / "response.json", result)
        if writer and failures:
            print("Hosted collection stopped. This run is incomplete.")
            return failures
    print(f"{mode}: {len(plan)} records in {folder}, {failures} collection errors")
    return failures


def records(kit, folder):
    manifest = load(folder / "run.json")
    if manifest["kit"] != kit.identity or manifest["edition"] != EDITION:
        raise ValueError("run belongs to a different kit revision")
    items = []
    for i, (name, repeat, case) in enumerate(manifest["plan"], 1):
        directory = folder / f"{i:04d}"
        request = load(directory / "request.json")
        if request["messages"] != kit.messages(name, manifest["style"]):
            raise ValueError(f"prompt changed in record {i}")
        if manifest["mode"] == "prepare":
            text = (directory / "answer.txt").read_bytes().decode("utf-8")
            if not text.strip():
                raise ValueError(f"empty manual response in record {i}")
            result = dict(text=text, finish="manual", tokens=None)
        else:
            result = load(directory / "response.json")
        items.append((name, case, request, result))
    return manifest, items, digest([manifest, items])

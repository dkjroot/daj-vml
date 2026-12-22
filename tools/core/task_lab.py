"""Isolated local scope trials. Only synthetic requirements and diagnostics leave this process."""

import argparse
import json

from domain_lab import HERE, digest, label, local_chat, save
from domain_library import Catalogue
from library_io import read
from task_demo import REQUESTS, SHOP, SOURCE, batch
from task_scope import compile_scope
from tree import Diagnostic

CARD = read(HERE / "task_card.md")
READINGS = (
    ("Can an idle service remain open while it has a producer and no close request?", True),
    ("May a service launch without a named close event?", False),
    ("Can a worker capture an &read Docs loan?", False),
    ("One accepted job is settled but uncollected. With outcomes 1 and an empty queue can I send another?", False),
    ("With 2 queued, 1 active, 3 settled including 2 collected, were 6 accepted?", True),
    ("Does an event fired before its registration still seal the service?", True),
    ("Can an interrupt replace a computed reply waiting for delivery with cancellation?", False),
    ("Can a dispatched guaranteed computation be cancelled halfway through?", False),
    ("After a timed join expires can I try to join again?", True),
    ("Does an expired drain deadline allow the scope to detach workers?", False),
    ("For x of type i32, is -5 < x well typed?", True),
    ("Is u32(-1) a valid explicitly typed constant in a clause?", False),
    ("On a checked atomic failure can the postcondition see a discarded write?", False),
    ("Does editing just local review prose invalidate a version 2 store code pin?", False),
)
TASKS = {
    "shop": ("Scope shop with sched and 250 ms. First service orders on shutdown uses checkout, "
             "queue 4, workers 2, outcomes 6. Then one finite job price uses discounted.",
             read(SOURCE), "@service(shutdown)", "", "SHUTDOWN"),
    "dual": ("Scope counter with host and 0 ms. Two services sharing event exit. First a uses "
             "checkout with queue 3, workers 2, outcomes 1. Then b uses discounted with queue 1, "
             "workers 1, outcomes 2.",
             """scope counter(host: Sched) drain_ms 0 {
  @service(exit) spawn a = checkout(queue: 3, workers: 2, outcomes: 1);
  @service(exit) spawn b = discounted(queue: 1, workers: 1, outcomes: 2);
}""", "outcomes: 1", "outcomes: 0", "BOUND"),
    "single": ("Scope once with clock and 500 ms. Only a finite job amount using discounted.",
               "scope once(clock: Sched) drain_ms 500 { spawn amount = discounted; }",
               "discounted", "invented", "LINK"),
}


def evaluate(text, expected, lib, *, edition=2):
    try:
        plan = compile_scope(text, lib)
    except Diagnostic as exc:
        return dict(status="rejected", code=exc.code, line=exc.at.line, reason=exc.message)
    if plan != expected:
        if edition == 2:
            actual, wanted = plan.describe(), expected.describe()
            for key in ("scope", "authority", "drain_ms"):
                if actual[key] != wanted[key]:
                    return dict(status="rejected", code="FIXED", reason=f"Expected {key} {wanted[key]}")
            if len(plan.tasks) != len(expected.tasks):
                return dict(status="rejected", code="FIXED", reason=f"Expected {len(expected.tasks)} launches")
            for i, (got, want) in enumerate(zip(actual["tasks"], wanted["tasks"]), 1):
                for key in ("name", "handler", "close", "queue", "workers", "outcomes"):
                    if got[key] != want[key]:
                        return dict(status="rejected", code="FIXED",
                                    reason=f"Launch {i} {key} must be {want[key]}, got {got[key]}")
        return dict(status="rejected", code="FIXED", reason="Recheck the requested scope and launches.")
    items = json.loads(read(REQUESTS))
    inputs = {}
    for task in plan.tasks:
        value = items["orders"][0] if task.handler.name == "checkout" else items["price"]
        inputs[task.name] = [value] if task.event else value
    report = batch(plan, inputs)
    if report["failure"] or not report["clean"]:
        raise AssertionError("unclean trial")
    for task in plan.tasks:
        outcome, = report["results"][task.name]
        # Zero grace may cancel before dispatch. Every job still has an outcome.
        if outcome["kind"] == "cancelled" and plan.drain_ms == 0:
            if outcome["value"] != inputs[task.name][0]:
                raise AssertionError("missing cancellation input")
        elif outcome["value"] != ({"ok": {"gross": 597, "total": 507}}
                                  if task.handler.name == "checkout" else 507):
            raise AssertionError("unexpected worker answer")
    return dict(status="verified")


def controls(lib):
    expected = {}
    for name, (_, good, before, after, fault) in TASKS.items():
        expected[name] = plan = compile_scope(good, lib)
        bad = good.replace(before, after)
        if (evaluate(good, plan, lib)["status"] != "verified"
                or evaluate(bad, plan, lib).get("code") != fault):
            raise AssertionError(f"bad control for {name}")
    return expected


def run(args):
    lib = Catalogue.load(SHOP)
    expected = controls(lib)
    print("3 scopes executed and 3 faulty launches rejected.", flush=True)
    if args.action == "baseline":
        return
    folder = HERE / ".runs" / label(args.name)
    replay = args.action == "replay"
    rules = digest([CARD, TASKS, READINGS, lib.code_snapshot])
    if replay:
        info = json.loads(read(folder / "plan.json"))
        if info["rules"] != rules:
            raise ValueError("trial materials changed")
    else:
        folder.mkdir(parents=True, exist_ok=False)
        info = dict(rules=rules, model=args.model, setup=args.setup, attempts=2, repair=args.repair, edition=2)
        save(folder / "plan.json", info)

    def ask(key, prompt):
        path = folder / key
        request = dict(model=info["model"], temperature=0, max_tokens=4096, stream=False,
                       messages=[dict(role="system", content=CARD), dict(role="user", content=prompt)])
        if replay:
            if request != json.loads(read(path / "request.json")):
                raise ValueError(f"prompt drift for {key}")
            return json.loads(read(path / "response.json"))["text"]
        path.mkdir()
        save(path / "request.json", request)
        response = local_chat(args.port, request, 240)
        save(path / "response.json", response)
        return response["text"]

    agreements = unknown = 0
    for i, (question, answer) in enumerate(READINGS):
        reply = ask(f"read-{i}", "Independent reading. Answer just YES or NO. " + question).strip().upper()
        unknown += reply not in {"YES", "NO"}
        agreements += reply == ("YES" if answer else "NO")
    print(f"Readings agreed {agreements}/{len(READINGS)}, unclear {unknown}.", flush=True)
    for name, (task, good, before, after, _) in TASKS.items():
        base = "Write just the requested scope. " + task
        prompt = base
        if info["repair"]:
            bad = good.replace(before, after)
            prompt += "\nRepair this:\n" + bad + "\n" + json.dumps(evaluate(bad, expected[name], lib))
        for i in (1, 2):
            key = f"{name}-{i}"
            text = ask(key, prompt)
            result = evaluate(text, expected[name], lib, edition=info.get("edition", 1))
            path = folder / key / "result.json"
            if replay:
                if result != json.loads(read(path)):
                    raise ValueError(f"decision changed for {key}")
            else:
                save(path, result)
            print(name, i, result["status"], result.get("code", ""), flush=True)
            if result["status"] == "verified":
                break
            prompt = base + "\nRepair this:\n" + text + "\n" + json.dumps(result)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    actions.add_parser("baseline")
    actions.add_parser("replay").add_argument("name", type=label)
    local = actions.add_parser("local")
    local.add_argument("name", type=label)
    local.add_argument("--repair", action="store_true")
    local.add_argument("--model", default="local-chat")
    local.add_argument("--setup", required=True)
    local.add_argument("--port", type=int, default=8011)
    run(cli.parse_args())

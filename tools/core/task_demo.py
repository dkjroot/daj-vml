"""A bounded host adapter. Batch input and the collected report belong to the caller."""

from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path

from domain_library import Catalogue
from library_io import distinct, read
from task_scope import compile_scope

EXAMPLES = Path(__file__).parent / "examples"
SHOP = EXAMPLES / "quotation" / "quotation.toml"
SOURCE = EXAMPLES / "tasks" / "shop.daj"
REQUESTS = EXAMPLES / "tasks" / "requests.json"


def batch(plan, values):
    if type(values) is not dict or values.keys() != {p.name for p in plan.tasks}:
        raise ValueError("expected one input per task")
    jobs = {p.name: values[p.name] for p in plan.tasks if not p.event}
    collected = {p.name: [] for p in plan.tasks}
    with plan.start(jobs) as scope:
        for p in plan.tasks:
            if not p.event:
                continue
            if type(values[p.name]) is not list:
                raise ValueError("service input must be a list")
            worker = scope.tasks[p.name]
            for item in values[p.name]:
                while (offer := worker.offer(item)).kind == "full":
                    # A full queue implies at least one outstanding outcome.
                    collected[p.name].append(worker.collect(timeout=None))
                if offer.kind != "accepted":
                    raise RuntimeError("service closed before accepting the batch")
            worker.stop("producer")
    for name, remaining in scope.remaining.items():
        collected[name].extend(remaining)
    return dict(clean=scope.clean, failure=scope.failure, escalated=scope.escalated,
                results={k: [asdict(o) for o in outcomes] for k, outcomes in collected.items()})


def shutdown(plan, interrupt):
    """Force both workers to wait on replies before filling their queue."""
    inputs = json.loads(read(REQUESTS))
    with plan.start({"price": inputs["price"]}, blocked={"orders"}) as scope:
        worker = scope.tasks["orders"]
        for i in range(6):
            if worker.offer(inputs["orders"][i % 3]).kind != "accepted":
                raise RuntimeError("unexpected admission failure")
            if i == 1:
                with scope.cv:
                    if not scope.cv.wait_for(lambda: worker.status().waiting_reply == 2, 5):
                        raise RuntimeError("workers failed to reach the simulated reply wait")
        before = worker.status()
        extra = inputs["orders"][0]
        full = worker.offer(extra)
        if interrupt:
            worker.interrupt()
        else:
            scope.signal("shutdown")
        sealed = worker.offer(extra)
        if (full.kind, sealed.kind) != ("full", "closed") or full.returned is not extra or sealed.returned is not extra:
            raise RuntimeError("lost a refused input")
    outcomes = scope.remaining["orders"]
    if ([o.sequence for o in outcomes] != list(range(6)) or scope.failure
            or scope.remaining["price"][0].value != 507):
        raise RuntimeError("missing or unexpected result")
    return dict(before=asdict(before), after=asdict(worker.status()),
                outcomes=dict(Counter(o.kind for o in outcomes)), clean=scope.clean)


def command(args):
    if args.command == "worker-demo":
        plan = compile_scope(read(SOURCE), Catalogue.load(SHOP), wasm=args.wasm)
        report = dict(drain=shutdown(plan, False), interrupt=shutdown(plan, True))
    else:
        plan = compile_scope(read(args.path), Catalogue.load(args.library), wasm=args.wasm)
        report = plan.describe()
        if args.inputs:
            report.update(batch(plan, json.loads(read(args.inputs), object_pairs_hook=distinct)))
    print(json.dumps(report, indent=2))
    return 1 if report.get("failure") else 0

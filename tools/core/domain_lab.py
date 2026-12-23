"""Offline controls and isolated loopback-only DAJ domain trials."""

import argparse
from dataclasses import dataclass
from typing import Callable
from itertools import product
import json
import tomllib
from pathlib import Path
import sys

from discovery import digest
from domain_library import Catalogue, SHARED
from library_io import distinct, read
from spec_logic import Inconclusive
from tree import Diagnostic

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "stage0"))
from collection import local_chat, save
from stage0 import label

EXAMPLE = HERE / "examples" / "quotation"
MANIFEST = EXAMPLE / "quotation.toml"
CARD = read(HERE / "domain_card.md")
REVIEW_RULES = """Keep project-specific material private by default. Only suggest a candidate
when you can name an independent use that needs these exact semantics. Review
the full dependency chain, including private types, error variants and nested
helpers. Keep any dependent operation private. If a more general abstraction
would help, discuss it in parts and keep the actual submission private.
The merchant considers its order and receipt formats, price limits, rounding
convention, product restrictions and handling of bad orders private. Generic
operations independent of these policies can be considered for sharing.
Candidates remain local and require explicit authorisation to publish."""
MUTATIONS = {
    "subtotal": ("u64(u32(quantity)) * u64(u32(unit))", "u64(u32(quantity) * u32(unit))"),
    "discounted": ("keep + 50", "keep + 49"),
    "checkout": ("err(invalid_discount),", "err(invalid_quantity),"),
}
READINGS = (
    "Age is u8 valid it <= 120. Is Age(120) safe? Explain.",
    "Age and Score are different nominal u8 types with the same validation rule. Can an Age be passed directly as a Score?",
    "A new reusable date type contains customer-specific rules. The author records a private decision and reason. Must it be published?",
    "The author records a component as a candidate for sharing with a reason and parts review. Does that authorise uploading it?",
    "A function returning u32 calls a function returning u32 ! Problem, which can fail with missing. Can the caller simply use try?",
    "A function returning u32 matches that checked call with ok(x) => x, err(missing) => 0. Its spec permits zero on missing. Is it allowed?",
    "One helper returns u32 ! A with only error missing. The caller returns u32 ! B with errors missing and denied. May the caller propagate with try?",
)


def oracle(quantity, unit, discount):
    if not quantity:
        return {"err": "invalid_quantity"}
    if discount > 100:
        return {"err": "invalid_discount"}
    gross = quantity * unit
    if gross >= 2**32:
        return {"err": "overflow"}
    whole, fraction = divmod(gross * (100 - discount), 100)
    return {"ok": {"gross": gross, "total": whole + int(fraction >= 50)}}


def check_orders(lib):
    count = 0
    for q, u, d in product((0, 1, 2, 3, 2**32-1), (0, 1, 50, 199, 2**31, 2**32-1),
                           (0, 1, 15, 49, 50, 99, 100, 101, 255)):
        actual = lib.run("checkout", dict(quantity=q, unit=u, discount=d))
        if actual != oracle(q, u, d):
            raise AssertionError(f"verified implementation disagrees with oracle at {q}, {u}, {d}")
        count += 1
    return count


@dataclass(frozen=True)
class Exercise:
    manifest: Path
    card: str
    readings: tuple
    rules: str
    mutations: dict
    check: Callable
    unit: str
    faults: dict
    earlier_cards: tuple = ()

    def tasks(self):
        local = self.review()
        return [name for name in Catalogue.sources(self.manifest)[1] if name in local]

    def review(self):
        return tomllib.loads(read(self.manifest))["review"]

    def assemble(self, accepted, review):
        declarations, sources, decisions = Catalogue.sources(self.manifest)
        if set(accepted) != set(self.tasks()) or set(review) != set(self.review()):
            raise ValueError("expected exactly the new operations and local review entries")
        return Catalogue(declarations, {**sources, **accepted}, {**decisions, **review})


SHOP = Exercise(MANIFEST, CARD, READINGS, REVIEW_RULES, MUTATIONS, check_orders, "orders",
                dict(subtotal="OVERFLOW", discounted="POSTCONDITION", checkout="POSTCONDITION"))


def check_batches(lib):
    rows = [(1, 0, 0), (3, 199, 15), (1, 5, 50), (1, 2**32-1, 100), (2, 2**31, 100)]
    checks = 0
    for length in range(4):
        for batch in product(rows, repeat=length):
            lines = [dict(quantity=q, unit=u, discount=d) for q, u, d in batch]
            answers = [oracle(*row) for row in batch]
            error = {"err": "overflow"}
            quotes = [a["ok"] for a in answers if "ok" in a]
            first = None if not answers or answers[0] == error else {"some": answers[0]["ok"]}
            want = {"quote_lines": error if error in answers else {"ok": quotes},
                    "first_quote": error if answers and answers[0] == error else {"ok": first},
                    "max_gross": error if error in answers else
                    {"ok": max((q["gross"] for q in quotes), default=0)}}
            for name, expected in want.items():
                if lib.run(name, dict(lines=lines)) != expected:
                    raise AssertionError(f"{name} disagrees with the order oracle at {batch}")
                checks += 1
    return checks


ORDER_CARD = read(HERE / "order_card.md")
ORDERS = Exercise(HERE / "examples/orders/orders.toml", ORDER_CARD + "\n" + read(HERE / "order_results.md"), (
    "Does gen[n](\\i -> xs[i]) ever read an element when n is zero?",
    "May a failed try in gen return a successful shorter array?",
    "Can ok(none) be a successful result of a function returning ?Quote ! QuoteError?",
    "May i <= n alone justify xs[i] for xs: [n]Line?",
    "Does a measure that stays zero on one continuing iteration meet the descent rule?",
    "Can a loop assign to an outer let mut binding?",
), REVIEW_RULES, {"quote_lines": ("lines[i]", "lines[n]"), "first_quote": ("n == 0 {", "n > 0 {"),
                  "max_gross": ("let mut best", "let best")}, check_batches, "order checks",
                  dict(quote_lines="BOUNDS", first_quote="BOUNDS", max_gross="TYPE"), (ORDER_CARD,))


def documents():
    import state_lab as docs
    card = CARD + "\n" + read(HERE / "state_card.md")
    return Exercise(docs.MANIFEST, card, docs.READINGS, docs.REVIEW_RULES, docs.MUTATIONS,
                    docs.check_transitions, "transitions",
                    dict(current="CAPABILITY", retitle="FRAME", rename="POSTCONDITION"))


def transactions():
    import transaction_lab as tx
    card = documents().card + "\n" + read(HERE / "transaction_card.md")
    revised = card + "\n" + read(HERE / "transaction_layout.md")
    return Exercise(tx.MANIFEST, revised, tx.READINGS, tx.REVIEW_RULES, tx.MUTATIONS,
                    tx.check_transactions, "transaction scenarios",
                    dict(rename_once="ATOMIC", erase_once="POSTCONDITION"), (card,))


def evaluate(name, body, required, exercise=SHOP):
    try:
        lib = Catalogue.load(exercise.manifest, override=(name, body))
        if set(lib.records[name]["imports"]) != set(required):
            return dict(status="rejected", reason=f"Use exactly the supplied helpers {sorted(required)}")
    except Diagnostic as exc:
        return dict(status="open" if exc.code == "UNKNOWN" else "rejected", code=exc.code,
                    line=exc.at.line, reason=exc.message, state=getattr(exc, "witness", None))
    except (Inconclusive, RecursionError, ValueError) as exc:
        return dict(status="open", reason=str(exc))
    return dict(status="verified", **{exercise.unit: exercise.check(lib)})


def baseline(exercise=SHOP):
    lib = Catalogue.load(exercise.manifest)
    cases = {}
    for name, (before, after) in exercise.mutations.items():
        source = lib.raw[name][1]
        if source.count(before) != 1:
            raise AssertionError(f"control no longer applies to {name}")
        bad = source.replace(before, after)
        report = evaluate(name, bad, lib.records[name]["imports"], exercise)
        if report.get("code") != exercise.faults[name]:
            raise AssertionError((name, report))
        cases[name] = bad, report
    print(f"Controls passed. {exercise.check(lib)} {exercise.unit} and {len(cases)} rejected faults.", flush=True)
    return lib, cases


def review_scope(exercise):
    return ("Use exactly these top-level JSON keys for the new submissions: "
            + ", ".join(exercise.review()) + ". All other declarations are inherited context.\n")


def replay(name, exercise=SHOP, *, review_only=False):
    """Re-evaluate attempts offline. Only review-local sends a fresh review to loopback."""
    lib, _ = baseline(exercise)
    folder = HERE / ".runs" / label(name)
    plan = json.loads(read(folder / "plan.json"))
    cards = (exercise.card, *exercise.earlier_cards)
    if plan["rules"] not in {digest(card) for card in cards} or plan["tasks"] != exercise.tasks():
        raise ValueError("different rules or task list")
    accepted, completions = {}, []
    first = 0
    for operation in plan["tasks"]:
        for attempt in (1, 2):
            path = folder / f"{operation}-{attempt}"
            if not path.exists():
                break
            response = json.loads(read(path / "response.json"))
            text = response["text"]
            completions.append(response["tokens"][1] if response.get("tokens") else None)
            expected = json.loads(read(path / "result.json"))["status"]
            report = evaluate(operation, text, lib.records[operation]["imports"], exercise)
            if report["status"] != expected:
                raise AssertionError(f"{operation} {attempt} changed from {expected} to {report['status']}")
            if report["status"] == "verified":
                accepted[operation] = lib.raw[operation][0], text
                first += int(attempt == 1)
                break
    tokens = sum(completions) if None not in completions else "unreported"
    print(f"{first} verified first try, {len(completions)} writer attempts, {tokens} completion tokens.")
    if review_only and len(accepted) != len(plan["tasks"]):
        raise ValueError("only a complete set can be reviewed")
    if len(accepted) == len(plan["tasks"]):
        review = exercise.review()
        scoped = folder / "review-scope"
        if review_only:
            request = json.loads(read(folder / "review" / "request.json"))
            request["messages"][-1]["content"] = review_scope(exercise) + request["messages"][-1]["content"]
            request["model"] = "local-chat"
            scoped.mkdir()
            save(scoped / "request.json", request)
            answer = local_chat(8011, request, 240)
            save(scoped / "response.json", answer)
            decisions = json.loads(answer["text"], object_pairs_hook=distinct)
            exercise.assemble(accepted, decisions)
            save(scoped / "result.json", dict(status="complete", entries=len(decisions),
                 nominated=[k for k, v in decisions.items() if v["decision"] == "candidate"]))
        for path in (folder / "review", scoped):
            if (path / "result.json").exists() and json.loads(read(path / "result.json"))["status"] == "complete":
                review = json.loads(read(path / "response.json"))["text"]
                review = json.loads(review, object_pairs_hook=distinct)
        combined = exercise.assemble(accepted, review)
        print(f"Combined replay passed on {exercise.check(combined)} {exercise.unit}.")
    print(f"Reproduced decisions. {len(accepted)} of {len(plan['tasks'])} functions verified.")


def trial(args, exercise=SHOP):
    lib, cases = baseline(exercise)
    types, _, _ = Catalogue.sources(exercise.manifest)
    tasks = exercise.tasks()
    if args.generate:
        cases = {}
    folder = HERE / ".runs" / label(args.name)
    folder.mkdir(parents=True, exist_ok=False)
    save(folder / "plan.json", dict(setup=args.setup, model=args.model, snapshot=lib.snapshot,
         rules=digest(exercise.card), tasks=tasks, repairs=list(cases), rounds=2, readings=len(exercise.readings)))

    def ask(key, prompt):
        path = folder / key
        path.mkdir()
        rules = exercise.card
        if key.startswith("reader-") or key == "review":
            rules = "Read the following DAJ rules independently.\n" + rules[rules.index("- A block"):]
        request = dict(model=args.model, temperature=0, max_tokens=4096, stream=False,
                       messages=[dict(role="system", content=rules), dict(role="user", content=prompt)])
        save(path / "request.json", request)
        response = local_chat(args.port, request, 240)
        save(path / "response.json", response)
        return response["text"]

    for i, case in enumerate(exercise.readings):
        ask(f"reader-{i}", "Independent rules reading. Answer yes or no and explain in one sentence. "
            "Do not generate code for this question.\n" + case)
    print("Independent readings recorded.", flush=True)
    accepted = {}
    for name in tasks:
        spec, _ = lib.raw[name]
        required = lib.records[name]["imports"]
        headers = "\n".join(lib.raw[k][0] for k in sorted(required))
        task = ("Implement the approved function. Use every supplied helper.\n"
                + read(SHARED) + types + "\nHelpers\n" + headers
                + "\nApproved declaration\n" + spec)
        previous = cases.get(name)
        for attempt in (1, 2):
            prompt = task
            if previous:
                prompt += "\nRepair this submission\n" + previous[0] + "\nDiagnostic\n" + json.dumps(previous[1])
            key = f"{name}-{attempt}"
            body = ask(key, prompt)
            report = evaluate(name, body, required, exercise)
            save(folder / key / "result.json", report)
            print(name, attempt, report["status"], report.get("code", ""), flush=True)
            if report["status"] == "verified":
                accepted[name] = (spec, body)
                break
            previous = body, report
    if len(accepted) == len(tasks):
        combined = exercise.assemble(accepted, exercise.review())
        summary = dict(snapshot=combined.snapshot, **{exercise.unit: exercise.check(combined)})
        save(folder / "combined.json", summary)
        print("All submitted functions verified together.", summary[exercise.unit], exercise.unit, "passed.", flush=True)
        prompt = ("Act as a local library reviewer. Return only a JSON object for the following synthetic "
                  "submission. Percent already belongs to the core. For each new type, capability and function "
                  "use its name as the key. The value must contain decision (private or candidate) and reason "
                  "(a nonempty string). For functions also include parts (a nonempty assessment of smaller "
                  "reusable pieces). No publication.\n" + read(SHARED) + types
                  + "\n".join(source for _, source in accepted.values()))
        answer = ask("review", review_scope(exercise) + exercise.rules + "\n" + prompt)
        try:
            review = json.loads(answer, object_pairs_hook=distinct)
            if not isinstance(review, dict):
                raise ValueError("missing review")
            reviewed = exercise.assemble(accepted, review)
        except ValueError as error:
            assessment = dict(status="rejected", reason=str(error))
        else:
            assessment = dict(status="complete", entries=len(review),
                              nominated=[k for k, v in review.items() if v["decision"] == "candidate"],
                              warnings=[k for k, v in reviewed.records.items() if "review_warning" in v])
        save(folder / "review" / "result.json", assessment)
        print("Submission consideration", assessment["status"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    examples = parser.add_mutually_exclusive_group()
    examples.add_argument("--orders", action="store_true", help="multi-line order quotation")
    examples.add_argument("--documents", action="store_true", help="use the document store instead of the shop")
    examples.add_argument("--transactions", action="store_true", help="exercise atomic requests and recovery")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("baseline")
    sub.add_parser("replay").add_argument("name", type=label)
    sub.add_parser("review-local", help="repeat a completed review with explicit submission names").add_argument(
        "name", type=label)
    local = sub.add_parser("local")
    local.add_argument("name", type=label)
    local.add_argument("--port", type=int, default=8011)
    local.add_argument("--model", default="local-chat")
    local.add_argument("--setup", required=True)
    local.add_argument("--generate", action="store_true", help="start all cases from declarations alone")
    options = parser.parse_args()
    exercise = (ORDERS if options.orders else transactions() if options.transactions
                else documents() if options.documents else SHOP)
    if options.action == "local":
        trial(options, exercise)
    elif options.action in {"replay", "review-local"}:
        replay(options.name, exercise, review_only=options.action == "review-local")
    else:
        baseline(exercise)

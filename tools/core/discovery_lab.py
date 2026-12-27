"""Frozen two-file exercise. Loopback writer and independent reading, or offline replay."""

import argparse
import json

from domain_lab import HERE, MANIFEST, REVIEW_RULES, label, local_chat, save
from domain_library import Catalogue
from library import Library
from library_io import distinct, manifest, read
from spec_logic import Inconclusive
from unified import index

ORDERS = HERE / "examples/orders"
FILES = ("first_price", "quote_lines")


def fixture():
    pure = Library(manifest(HERE / "examples/library.toml"))
    return Catalogue.load(MANIFEST, pure=pure)


def prompt(lib, mode):
    items = index(lib)
    # Keep the frozen Milestone 12 discovery prompt identical for offline replay.
    specs = "\n".join(v["spec"] for k, v in sorted(items.items())
                      if k != "sort" and v["mixed_callable"] and not v["replacement"])
    rules = read(HERE / "order_card.md").split("- A block", 1)[1]
    form = ("full function source including declaration" if mode == "text"
            else "braced body only, without the declaration")
    targets = "\n".join(read(ORDERS / (k + ".spec.daj")) for k in FILES)
    return (f"One Core discovery 1\n- A block{rules}\n{read(HERE / 'order_results.md')}\n{REVIEW_RULES}\n"
            "Reuse available operations. Options can be constructed but there is no option match or unwrap. "
            "Check a possible past-end index with short-circuit and. Call helpers by name without imports.\n"
            f"Available local interfaces\n{specs}\nImplement both approved declarations below. "
            "Find the first matching unit price in sorted keys and quote every line, keeping duplicates. "
            "An overflow rejects the whole quotation.\n" + targets +
            '\nReply only with a JSON object keyed by first_price and quote_lines. Each entry has '
            f'a "source" string ({form}) and a "review" object containing "decision" (private or candidate), '
            '"reason" and "parts" strings. Escape newlines and backslashes in JSON.')


def check(lib, mode, text):
    obj = json.loads(text, object_pairs_hook=distinct)
    if not isinstance(obj, dict) or set(obj) != set(FILES):
        raise ValueError("expected exactly two named edits")
    types, sources, reviews = Catalogue.sources(MANIFEST)
    for k in FILES:
        spec = read(ORDERS / (k + ".spec.daj"))
        entry = obj[k]
        if not isinstance(entry, dict) or set(entry) != {"source", "review"} or not isinstance(entry["source"], str):
            raise ValueError(f"expected source and review for {k}")
        body = entry["source"]
        sources[k] = (spec, spec + "\n" + body if mode == "body" else body)
        reviews[k] = entry["review"]
    result = Catalogue(types, sources, reviews, pure=lib.pure, previous=lib)
    imports = {k: sorted(result.records[k]["imports"]) for k in FILES}
    # Score independently of source spelling.
    if "lower" not in imports["first_price"] or "quote" not in imports["quote_lines"]:
        raise ValueError("repeated work, look for an existing operation with the necessary guarantees")
    return dict(imports=imports, decisions={k: reviews[k]["decision"] for k in FILES})


def run(name, replay):
    root = HERE / ".runs" / label(name)
    if not replay:
        root.mkdir(parents=True)
    lib = fixture()

    def ask(key, content):
        request = dict(model="local-chat", temperature=0, max_tokens=4096, stream=False,
                       messages=[dict(role="user", content=content)])
        path = root / (key + ".json")
        if replay:
            saved = json.loads(read(path))
            if saved["request"] != request:
                raise ValueError("prompt drift")
            return saved["response"]
        response = local_chat(8011, request, 240)
        save(path, dict(request=request, response=response))
        return response

    reader = ask("reader", "Independent rules reading. A lower bound returns the first index whose "
                 "key is at least the query, or n if none. Does a return below n alone prove equality? "
                 "Answer yes or no with one reason.")
    print("Independent reading starts with no:", reader["text"].lower().startswith("no"))
    for mode in ("text", "body"):
        initial = content = prompt(lib, mode)
        for attempt in (1, 2):
            reply = ask(f"{mode}-{attempt}", content)
            print(mode, attempt, reply["tokens"])
            try:
                print(check(lib, mode, reply["text"]))
                break
            except (ValueError, Inconclusive) as exc:
                print("rejected", getattr(exc, "code", type(exc).__name__))
                content = initial + "\nPrior reply\n" + reply["text"] + "\nCorrect both files. Diagnostic\n" + str(exc)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("name")
    p.add_argument("--replay", action="store_true")
    args = p.parse_args()
    run(args.name, args.replay)

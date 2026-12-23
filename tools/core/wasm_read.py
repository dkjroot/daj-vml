"""Unscored, independent readings of the first Wasm host boundary on loopback."""

import argparse
import json

from domain_lab import HERE, label, local_chat, read, save


QUESTIONS = (
    ("May a conditional proof with an unresolved helper be emitted?", False),
    ("Can a writer relax the approved postcondition in the implementation?", False),
    ("Does a proof covering every u32 length entitle the host to run length 4097?", False),
    ("Does length 4096 satisfy the host length limit?", True),
    ("Can true be passed as u8 one?", False),
    ('Is {"some":0} a present u32?', True),
    ("Is the i32 remainder of -7 divided by 3 equal to -1?", True),
    ("Can the compiler allow an overflowing u32 addition if a later subtraction cancels it?", False),
    ("For an empty xs, can n > 0 and xs[0] == 1 safely yield false when n is its length?", True),
    ("After copying xs to a mutable ys, must xs retain its values when ys is sorted?", True),
    ("Can search with pre sorted(xs) run on [3,1] and silently return none?", False),
    ("Does the compiled module evaluate the loop invariants at every iteration?", False),
    ("Can a fuel stop occur without a source contract violation?", True),
    ("Do agreeing browser and native executions establish correctness of the compiler?", False),
)


def readings(card, questions, description):
    cli = argparse.ArgumentParser(description=description)
    cli.add_argument("action", choices=("local", "replay"))
    cli.add_argument("name", type=label)
    args = cli.parse_args()
    folder = HERE / ".runs" / args.name
    rules = read(HERE / card)
    replies = []
    if args.action == "local":
        folder.mkdir(parents=True, exist_ok=False)
    for i, (question, _) in enumerate(questions):
        request = dict(model="local-chat", temperature=0, max_tokens=1024, stream=False,
                       messages=[dict(role="system", content=rules), dict(role="user", content=question)])
        path = folder / f"{i}.json"
        if args.action == "local":
            save(path, dict(request=request, response=local_chat(8011, request, 240)))
        item = json.loads(read(path))
        if item["request"] != request:
            raise ValueError("reading materials changed")
        replies.append(item["response"]["text"].strip().upper())
    unclear = [i for i, reply in enumerate(replies) if reply not in ("YES", "NO")]
    disagreements = [i for i, (_, key) in enumerate(questions)
                     if i not in unclear and (replies[i] == "YES") != key]
    print(f"{len(questions)} readings. Unclear {unclear}. Disagreements {disagreements}.")


if __name__ == "__main__":
    readings("wasm_card.md", QUESTIONS, __doc__)

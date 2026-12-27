"""Offline baseline and local-only port-8011 trials for unified Core and the compiler tool server."""

import argparse
import json
from pathlib import Path
import re

from desk import BOOK, EXAMPLES, Programs, UI
from domain_lab import CARD, HERE, label
from library_io import read
from storage_lab import questioner
from tool_server import ToolServer


PURE_MANIFEST = EXAMPLES / "library.toml"

DISCOUNT_SPEC = """@guaranteed
fn line_net(gross: Cents, off: Percent) -> r: Cents
  post u32(r) == (u32(gross) * (100 - u32(u8(off))) + 50) / 100
"""

DISCOUNT_BODY = """@guaranteed
fn line_net(gross: Cents, off: Percent) -> r: Cents
  post u32(r) == (u32(gross) * (100 - u32(u8(off))) + 50) / 100
{
  discounted(gross, off)
}
"""

DEFECTIVE_SETTLE = """@guaranteed
fn ui_settle(outcome: ReplyOutcome, is_place: bool, has_stock: bool) -> r: UiSettlement
  post u8(outcome) == 0 => u8(r.phase) == 0 and not r.keep_token and r.clear_draft == is_place and r.reset_filter and r.refresh_book
  post u8(outcome) == 1 => u8(r.phase) == 0 and not r.keep_token and not r.clear_draft and not r.reset_filter and r.refresh_book == has_stock
  post u8(outcome) == 2 => u8(r.phase) == 2 and r.keep_token and not r.clear_draft and not r.reset_filter and not r.refresh_book
{
  if u8(outcome) == 0 {
    {phase: UiPhase(0), keep_token: false, clear_draft: is_place, reset_filter: true, refresh_book: true}
  } else {
    {phase: UiPhase(0), keep_token: false, clear_draft: false, reset_filter: false, refresh_book: has_stock}
  }
}
"""

UI_READINGS = (
    ("The HTTP reply to 'place' was lost in transit (outcome 2). Does the browser keep the exact request token?", True),
    ("While awaiting retry after a lost reply (phase 2), can the operator click 'Place order' as a new submission?", False),
    ("The server rejected an order with HTTP 400 for insufficient stock (outcome 1). Are the draft lines cleared?", False),
    ("After a confirmed 'change' request (outcome 0, is_place false), are the draft lines cleared?", False),
    ("After a confirmed 'place' request (outcome 0, is_place true), are the draft lines cleared?", True),
    ("While a request is currently in flight (phase 1), is the 'Retry the same request' button shown?", False),
    ("While awaiting retry (phase 2) with a saved payload, does ui_begin accept a retry attempt?", True),
    ("When the desk is idle (phase 0) with a valid preview, does calculate rotate the draft token?", True),
)


def check_ui_readings(code: Programs) -> list[bool]:
    settled_lost = code.ui_settle.run(dict(outcome=2, is_place=True, has_stock=True))
    controls_lost = code.ui_controls.run(dict(phase=2, has_preview=True, line_count=1, can_add=True))
    settled_rejected = code.ui_settle.run(dict(outcome=1, is_place=True, has_stock=True))
    settled_change = code.ui_settle.run(dict(outcome=0, is_place=False, has_stock=False))
    settled_place = code.ui_settle.run(dict(outcome=0, is_place=True, has_stock=False))
    controls_sending = code.ui_controls.run(dict(phase=1, has_preview=True, line_count=1, can_add=True))
    retry_step = code.ui_begin.run(dict(phase=2, retry=True, has_payload=True))
    controls_idle = code.ui_controls.run(dict(phase=0, has_preview=True, line_count=1, can_add=True))
    observed = [
        settled_lost["keep_token"],
        not controls_lost["disable_place"] and code.ui_begin.run(
            dict(phase=2, retry=False, has_payload=True))["accepted"],
        settled_rejected["clear_draft"],
        settled_change["clear_draft"],
        settled_place["clear_draft"],
        controls_sending["show_retry"],
        retry_step["accepted"],
        controls_idle["rotate_token"],
    ]
    expected = [truth for _, truth in UI_READINGS]
    if observed != expected:
        raise ValueError(f"UI reading oracle mismatch: {observed} != {expected}")
    return observed


def baseline() -> dict:
    """Verify tool-server discovery, counterexample repair, Wasm execution and UI session proofs offline."""
    code = Programs()
    check_ui_readings(code)

    book_server = ToolServer(default_catalogue=BOOK, default_library=PURE_MANIFEST)
    found = book_server.call_tool("daj_find", dict(spec=DISCOUNT_SPEC))
    compatible = [m["name"] for m in found["matches"] if m["status"] == "compatible" and not m.get("replacement")]
    if "discounted" not in compatible:
        raise ValueError(f"expected discounted in contract search, got {found}")

    formatted = book_server.call_tool("daj_format", dict(source=DISCOUNT_BODY))["formatted"]
    verified = book_server.call_tool("daj_verify", dict(source=formatted, against=DISCOUNT_SPEC))
    if verified["status"] != "verified":
        raise ValueError(f"expected verified composition, got {verified}")
    executed = book_server.call_tool("daj_run", dict(source=formatted, inputs=dict(gross=1295, off=10), wasm=True))
    if executed["result"] != 1166:
        raise ValueError(f"unexpected Wasm result {executed}")

    ui_server = ToolServer(default_catalogue=UI)
    rejected = ui_server.call_tool("daj_verify", dict(replace="ui_settle", source=DEFECTIVE_SETTLE))
    if rejected["status"] != "rejected" or "issue" not in rejected:
        raise ValueError(f"expected structured rejection on defective ui_settle, got {rejected}")
    repaired_src = read(EXAMPLES / "desk" / "ui_settle.daj")
    repaired = ui_server.call_tool("daj_verify", dict(replace="ui_settle", source=repaired_src))
    if repaired["status"] != "verified":
        raise ValueError(f"expected repaired ui_settle to verify, got {repaired}")

    explained = ui_server.call_tool("daj_explain", dict(name="ui_settle"))
    if "keep_token" not in explained["english"]:
        raise ValueError("expected plain-English explanation to cover keep_token")

    return dict(
        discovered=compatible,
        composed_wasm=executed["result"],
        rejected_code=rejected["issue"]["code"],
        repaired_checks=repaired["checks"],
        ui_readings=len(UI_READINGS),
    )


def prompt(server: ToolServer, task: str) -> str:
    if task == "compose":
        idx = server.call_tool("daj_index", dict(catalogue=str(BOOK), library=str(PURE_MANIFEST)))
        helper_spec = idx["functions"]["discounted"]["spec"]
        percent_spec = idx["types"]["Percent"]["spec"]
        cents_spec = idx["types"]["Cents"]["spec"]
        return "\n".join((CARD, cents_spec, percent_spec, helper_spec, DISCOUNT_SPEC,
                          "Implement line_net by reusing the matching verified operation."))
    if task == "repair_ui":
        idx = server.call_tool("daj_index", dict(catalogue=str(UI)))
        types_block = "\n".join(v["spec"] for v in idx["types"].values())
        rejected = server.call_tool("daj_verify", dict(catalogue=str(UI), replace="ui_settle",
                                                       source=DEFECTIVE_SETTLE))
        return "\n".join((CARD, types_block, idx["functions"]["ui_settle"]["spec"],
                          "Repair this defective body.", DEFECTIVE_SETTLE,
                          "Verifier diagnostic", json.dumps(rejected["issue"])))
    raise ValueError(f"unknown task {task!r}")


def evaluate_task(server: ToolServer, task: str, answer: str) -> dict:
    clean = server.call_tool("daj_format", dict(source=answer))["formatted"]
    if task == "compose":
        res = server.call_tool("daj_verify", dict(catalogue=str(BOOK), library=str(PURE_MANIFEST),
                                                  source=clean, against=DISCOUNT_SPEC))
        if res["status"] != "verified":
            raise ValueError(json.dumps(res.get("issue", res)))
        out = server.call_tool("daj_run", dict(catalogue=str(BOOK), library=str(PURE_MANIFEST),
                                               source=clean, inputs=dict(gross=1295, off=10), wasm=True))
        if out["result"] != 1166:
            raise ValueError(f"unexpected Wasm output {out}")
        return res
    if task == "repair_ui":
        res = server.call_tool("daj_verify", dict(catalogue=str(UI), replace="ui_settle", source=clean))
        if res["status"] != "verified":
            raise ValueError(json.dumps(res.get("issue", res)))
        return res
    raise ValueError(f"unknown task {task!r}")


def run_trial(folder: Path, *, replay: bool = False, reader: bool = False) -> dict:
    baseline()
    ask = questioner(folder, replay, reader)
    server = ToolServer()
    if reader:
        explained = "\n\n".join(
            server.call_tool("daj_explain", dict(catalogue=str(UI), name=n))["english"]
            for n in ("ui_begin", "ui_controls", "ui_settle")
        )
        correct = 0
        for i, (question, truth) in enumerate(UI_READINGS):
            answer = ask(f"reader-{i}", explained + "\nAnswer yes, no or uncertain with one reason.\n" + question)
            prefix = re.match(r"^[\s*]*(yes|no)\b", answer.lower())
            said = prefix[1] if prefix else "uncertain"
            want = "yes" if truth else "no"
            correct += int(said == want)
            print(want, said, answer[:200])
        return dict(mode="reader", total=len(UI_READINGS), correct=correct)

    outcomes = {}
    for task in ("compose", "repair_ui"):
        initial = prompt(server, task)
        query = initial
        for attempt in (1, 2):
            answer = ask(f"{task}-{attempt}", query)
            try:
                evaluate_task(server, task, answer)
            except Exception as exc:
                outcomes[task] = dict(status="rejected", attempts=attempt, error=str(exc))
                query = initial + "\nPrior answer\n" + answer + "\nFix this problem\n" + str(exc)
            else:
                outcomes[task] = dict(status="verified", attempts=attempt)
                print(f"{task}: verified on attempt {attempt}", flush=True)
                break
    return dict(mode="writer", outcomes=outcomes)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="mode", required=True)
    sub.add_parser("baseline", help="run offline tool-server and UI Wasm baseline checks")
    loc = sub.add_parser("local", help="run or replay local port-8011 writer/reader trials")
    loc.add_argument("name")
    loc.add_argument("--replay", action="store_true")
    loc.add_argument("--reader", action="store_true")
    args = p.parse_args(argv)
    if args.mode == "baseline":
        print(json.dumps(baseline(), indent=2))
        return 0
    report = run_trial(HERE / ".runs" / label(args.name), replay=args.replay, reader=args.reader)
    if report["mode"] == "writer" and any(v["status"] != "verified" for v in report["outcomes"].values()):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

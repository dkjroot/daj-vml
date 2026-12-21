"""DAJ Stage 0. Run with --help. Python 3.11+, standard library only."""
import argparse
import re
import sys

from collection import RUNS, start
from materials import EDITION, STYLES, Kit
from review import make_review, report


def label(value):
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,62}", value):
        raise argparse.ArgumentTypeError("start with a letter, then letters, digits, _ or -")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for verb in ("list", "prompt", "prepare", "run", "calibrate", "review", "report"):
        p = commands.add_parser(verb)
        if verb in ("prepare", "run", "calibrate", "review", "report"):
            p.add_argument("name", type=label, help="local run name")
        if verb in ("prompt", "prepare", "run", "calibrate"):
            p.add_argument("--style", choices=STYLES, default="rust")
        if verb == "prompt":
            p.add_argument("task")
        if verb in ("prepare", "run"):
            p.add_argument("--tasks", nargs="+", help="default: all 40 tasks")
            p.add_argument("--setup", required=True, help="model revision, quantisation, hardware and context")
            p.add_argument("--repeats", type=int, default=1)
            p.add_argument("--cap", type=int, default=1024)
            p.add_argument("--temperature", type=float, default=0.0)
        if verb == "run":
            p.add_argument("--port", type=int, required=True)
            p.add_argument("--model", required=True)
            p.add_argument("--timeout", type=int, default=180)
        if verb in ("review", "report"):
            p.add_argument("--round", type=label, default="first")
        if verb == "report":
            p.add_argument("--compare", type=label)
    args = parser.parse_args(argv)
    kit = Kit()
    if args.command == "list":
        print(EDITION, kit.identity)
        for name, task in kit.tasks.items():
            print(f"{name:14} {task['kind']:10} {task['level']:7} {task['ask']}")
        return 0
    if args.command == "prompt":
        if args.task not in kit.tasks:
            parser.error("unknown task")
        for msg in kit.messages(args.task, args.style):
            print(msg["role"].upper(), msg["content"], sep="\n")
        return 0
    folder = RUNS / args.name
    if args.command == "review":
        make_review(kit, folder, args.round)
    elif args.command == "report":
        return int(report(kit, folder, args.round, args.compare))
    elif args.command == "calibrate":
        start(kit, folder, "calibrate", args.style, [], "calibration fixtures")
        make_review(kit, folder, "first")
    else:
        return int(bool(start(kit, folder, args.command, args.style,
                              args.tasks or list(kit.tasks), args.setup,
                              getattr(args, "model", None), getattr(args, "port", None),
                              args.cap, args.temperature, args.repeats,
                              getattr(args, "timeout", 180))))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError) as exc:
        sys.exit(f"Stage 0: {exc}")

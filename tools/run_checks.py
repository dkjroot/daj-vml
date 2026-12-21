#!/usr/bin/env python3
"""Run every local check. Prints a short summary on success, the failing
output otherwise, and exits non-zero if anything failed.

Usage: python tools/run_checks.py
"""
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent

CHECKS = [
    ("vision docs", [sys.executable, str(TOOLS / "check_docs.py")], TOOLS),
    ("Stage 0 kit", [sys.executable, "-m", "unittest", "-q", "test_stage0", "test_examiner",
                     "test_hosted", "test_paired"], TOOLS / "stage0"),
    ("tokcost tests", [sys.executable, "-m", "unittest", "-q", "test_tokcost"], TOOLS / "tokcost"),
]


def main() -> int:
    failed = []
    for name, cmd, cwd in CHECKS:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
        if result.returncode == 0:
            print(f"ok    {name}")
        else:
            failed.append(name)
            print(f"FAIL  {name} (exit {result.returncode})")
            print((result.stdout + result.stderr).rstrip())
    if failed:
        print(f"\n{len(failed)} of {len(CHECKS)} checks failed: {', '.join(failed)}")
        return 1
    print(f"\nAll {len(CHECKS)} checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

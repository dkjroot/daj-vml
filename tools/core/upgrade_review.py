"""Opt-in draft review delivery for trusted CI jobs. Never merge or push to the base."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile


def run(*args, cwd=None, data=None):
    result = subprocess.run(args, cwd=cwd, input=data, capture_output=True)
    if result.returncode:
        # Do not echo credentials or private remote URLs from a failed command.
        raise RuntimeError(f"{args[0]} {args[1]} failed with exit {result.returncode}")
    return result.stdout.decode("utf-8").strip()


def publish(result, provider, base):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*", base):
        raise ValueError("invalid target branch")
    run("git", "check-ref-format", "refs/heads/" + base)
    if run("git", "rev-parse", "--show-prefix") or run("git", "status", "--porcelain"):
        raise ValueError("publish from a clean repository root in trusted CI")
    head = run("git", "rev-parse", "HEAD")
    remote = run("git", "ls-remote", "--heads", "origin", "refs/heads/" + base)
    if remote.split()[:1] != [head]:
        raise ValueError("check out the current target branch before publishing")
    patch = result["patch"].encode("utf-8")
    key = hashlib.sha256(base.encode() + b"\0" + patch).hexdigest()[:20]
    branch = "codex/daj-upgrade-" + key
    title = "Use current verified DAJ components"
    body = ("Checked against the unchanged consumer declarations. Review any previously "
            "unspecified behaviour and performance before merging.\n\n"
            + "\n".join("- " + s for s in result["changes"])
            + "\n\nLibrary snapshot " + result["snapshot"])
    if provider == "github":
        query = ["gh", "pr", "list", "--head", branch, "--base", base, "--state", "open", "--json", "number"]
        create = ["gh", "pr", "create", "--draft", "--head", branch, "--base", base,
                  "--title", title, "--body", body]
    else:
        query = ["glab", "mr", "list", "--source-branch", branch, "--target-branch", base, "--output", "json"]
        create = ["glab", "mr", "create", "--draft", "--source-branch", branch, "--target-branch", base,
                  "--title", title, "--description", body, "--yes"]
    if json.loads(run(*query)):
        print(f"Open review already exists for {branch}.")
        return
    with tempfile.TemporaryDirectory() as temp:
        checkout = Path(temp) / "proposal"
        run("git", "worktree", "add", "--detach", str(checkout), head)
        try:
            run("git", "apply", "--index", "-", cwd=checkout, data=patch)
            run("git", "diff", "--cached", "--check", cwd=checkout)
            run("git", "commit", "-m", title, cwd=checkout)
            ref = "refs/heads/" + branch
            existing = run("git", "ls-remote", "--heads", "origin", ref)
            if existing:
                # A retry after a successful push but a failed review API call.
                # Never adopt or overwrite a different proposed change.
                run("git", "fetch", "--no-tags", "origin", ref, cwd=checkout)
                tree = run("git", "rev-parse", "HEAD^{tree}", cwd=checkout)
                if (run("git", "rev-parse", "FETCH_HEAD^{tree}", cwd=checkout) != tree
                        or run("git", "rev-parse", "FETCH_HEAD^", cwd=checkout) != head):
                    raise ValueError(f"Existing proposal {branch} differs. Review manually.")
            else:
                run("git", "push", "origin", "HEAD:" + ref, cwd=checkout)
        finally:
            run("git", "worktree", "remove", "--force", str(checkout))
    print(run(*create))

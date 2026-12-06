"""Check the vision docs: links, anchors, code fences, table widths,
line endings and encoding.

Usage: python tools/check_docs.py [folder]   (default: vision/)
"""
import os
import re
import sys

root = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vision")
docs = sorted(n for n in os.listdir(root) if n.endswith(".md"))


def slug(heading):
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


anchors = {}
texts = {}
for name in docs:
    with open(os.path.join(root, name), encoding="utf-8") as f:
        text = f.read()
    texts[name] = text
    body = re.sub(r"```.*?```", "", text, flags=re.S)
    anchors[name] = {slug(h) for h in re.findall(r"^#+ (.+)$", body, re.M)}

problems = []
for name, text in texts.items():
    body = re.sub(r"```.*?```", "", text, flags=re.S)
    body = re.sub(r"`[^`\n]*`", "", body)
    if text.count("```") % 2:
        problems.append(f"{name}: unbalanced code fences")
    if "â€" in text or "﻿" in text:
        problems.append(f"{name}: mojibake or BOM")
    if "\r\n" in text:
        problems.append(f"{name}: CRLF line endings")
    width = None
    for lineno, line in enumerate(re.sub(r"```.*?```", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S).split("\n"), 1):
        if line.startswith("|"):
            cells = len(re.findall(r"(?<!\\)\|", re.sub(r"`[^`]*`", lambda m: m.group(0).replace("|", ""), line))) - 1
            if width is None:
                width = cells
            elif cells != width:
                problems.append(f"{name}:{lineno}: table row has {cells} cells, header has {width}")
        else:
            width = None
    for target in re.findall(r"\]\(([^)]+)\)", body):
        if target.startswith("http"):
            continue
        path, _, anchor = target.partition("#")
        doc = path or name
        full = os.path.join(root, doc)
        if not os.path.exists(full):
            problems.append(f"{name}: missing file {doc}")
            continue
        if anchor and doc in anchors and anchor not in anchors[doc]:
            problems.append(f"{name}: broken anchor {doc}#{anchor}")

if problems:
    print("\n".join(problems))
    sys.exit(1)
print(f"OK: {len(docs)} docs, all links and anchors resolve, fences balanced, LF, no mojibake")

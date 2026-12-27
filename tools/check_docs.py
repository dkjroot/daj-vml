"""Check project Markdown docs: links, anchors, code fences, table widths,
line endings and encoding.

Usage: python tools/check_docs.py [folder]   (default: repo README + vision/ + tools/ docs)
"""
from pathlib import Path
import re
import sys

REPO = Path(__file__).resolve().parent.parent


def slug(heading: str) -> str:
    clean = re.sub(r"`([^`]*)`", r"\1", heading.strip().lower())
    clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", clean)
    return re.sub(r"[^\w\- ]", "", clean).replace(" ", "-")


def strip_fences(text: str):
    """Blank out fenced code blocks (``` or ~~~) while preserving line numbers."""
    out = []
    fence = None
    for lineno, line in enumerate(text.split("\n"), 1):
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence is None:
            if match:
                fence = (match.group(1)[0], len(match.group(1)), lineno)
                out.append("")
            else:
                out.append(line)
        else:
            ch, length, _ = fence
            if match and match.group(1)[0] == ch and len(match.group(1)) >= length and line.strip() == match.group(1):
                fence = None
            out.append("")
    return "\n".join(out), fence


def default_docs(repo: Path) -> list[Path]:
    found = [repo / "README.md"]
    found.extend(sorted((repo / "vision").glob("*.md")))
    found.extend(sorted((repo / "tools" / "stage0").glob("*.md")))
    found.extend(sorted((repo / "tools" / "core").glob("*.md")))
    return [p.resolve() for p in found if p.is_file()]


def main() -> int:
    if len(sys.argv) > 1:
        folder = Path(sys.argv[1]).resolve()
        docs = sorted(p.resolve() for p in folder.glob("*.md"))
        base = folder
    else:
        docs = default_docs(REPO)
        base = REPO

    anchors: dict[Path, set[str]] = {}
    texts: dict[Path, str] = {}
    stripped: dict[Path, str] = {}
    problems: list[str] = []

    for path in docs:
        label = path.relative_to(base).as_posix()
        raw = path.read_bytes()
        if b"\r\n" in raw:
            problems.append(f"{label}: CRLF line endings")
        text = raw.decode("utf-8")
        texts[path] = text
        body, unclosed = strip_fences(text)
        stripped[path] = body
        if unclosed is not None:
            problems.append(f"{label}:{unclosed[2]}: unbalanced code fence")
        if "â€" in text or "\ufeff" in text:
            problems.append(f"{label}: mojibake or BOM")
        headings = set()
        counts: dict[str, int] = {}
        for h in re.findall(r"^#+ (.+)$", body, re.M):
            s = slug(h)
            n = counts.get(s, 0)
            counts[s] = n + 1
            headings.add(s if n == 0 else f"{s}-{n}")
        anchors[path] = headings

    for path, body in stripped.items():
        label = path.relative_to(base).as_posix()
        width = None
        for lineno, line in enumerate(body.split("\n"), 1):
            if line.startswith("|"):
                scrubbed = re.sub(r"`[^`]*`", lambda m: m.group(0).replace("|", ""), line)
                cells = len(re.findall(r"(?<!\\)\|", scrubbed)) - 1
                if width is None:
                    width = cells
                elif cells != width:
                    problems.append(f"{label}:{lineno}: table row has {cells} cells, header has {width}")
            else:
                width = None
        prose = re.sub(r"`+[^`\n]*`+", "", body)
        for target in re.findall(r"(?<![A-Za-z0-9_])!?\[[^\[\]\n]+\]\(([^)\n]+)\)", prose):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            rel, _, anchor = target.partition("#")
            dest = (path.parent / rel).resolve() if rel else path
            if not dest.exists():
                problems.append(f"{label}: missing file {rel}")
                continue
            if anchor:
                if dest not in anchors and dest.is_file() and dest.suffix == ".md":
                    extra_body, _ = strip_fences(dest.read_text(encoding="utf-8"))
                    anchors[dest] = {slug(h) for h in re.findall(r"^#+ (.+)$", extra_body, re.M)}
                if dest in anchors and anchor not in anchors[dest]:
                    problems.append(f"{label}: broken anchor {rel or path.name}#{anchor}")

    if problems:
        print("\n".join(problems))
        return 1
    print(f"OK: {len(docs)} docs, all links and anchors resolve, fences balanced, LF, no mojibake")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Measure what DAJ's names, keywords, operators and layout cost in tokens.

Everything runs locally:

  fetch   downloads the tokeniser files listed in panel.toml into a local
          cache and records exactly what it got in panel.lock.json
  score   measures candidates.toml against every fetched tokeniser (offline)
  show    prints how each fetched tokeniser splits a piece of text (offline)
  sources counts complete Rust-style DAJ files including contracts and proofs (offline)
  lexicon builds lexicon.tsv, the words that are one token in every
          tokeniser, for naming things in DAJ programs (offline)

An item's cost in a context is the number of tokens that overlap its
characters. A token that also swallows a neighbouring space or bracket still
counts once, because that's what the model actually pays.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_PANEL = HERE / "panel.toml"
DEFAULT_CANDIDATES = HERE / "candidates.toml"
DEFAULT_CACHE = HERE / ".cache"
DEFAULT_LOCK = HERE / "panel.lock.json"

KINDS = ("names", "keywords", "operators")
SLOT = "{}"


class SetupError(Exception):
    """A problem the user has to fix (missing file, bad config, not fetched)."""


# ---------------------------------------------------------------------------
# Tokenisers


class Tokeniser:
    """A tokeniser reduced to what we need: token character spans, and the
    whole words in its vocabulary."""

    id: str

    def spans(self, text: str) -> list[tuple[int, int]]:
        raise NotImplementedError

    def whole_words(self) -> dict[str, float]:
        """Lowercase words (2+ letters) the vocabulary holds as one
        space-prefixed token, mapped to their position in the vocabulary as a
        fraction (0 = first). BPE adds frequent merges first, so a low
        position is a rough sign of a common word."""
        raise NotImplementedError


WHOLE_WORD = re.compile(r"[a-z]{2,}")
# Byte-level BPE marks a leading space with "Ġ", SentencePiece with "▁", some JSON vocabs with " ".
SPACE_MARKED_WORD = re.compile(r"[ Ġ▁]([a-z]{2,})")


class HFTokeniser(Tokeniser):
    """A Hugging Face tokenizer.json, loaded from a local file."""

    def __init__(self, id: str, path: Path):
        from tokenizers import Tokenizer

        self.id = id
        self._tok = Tokenizer.from_file(str(path))

    def spans(self, text):
        enc = self._tok.encode(text, add_special_tokens=False)
        return [tuple(o) for o in enc.offsets]

    def whole_words(self):
        vocab = self._tok.get_vocab()
        size = max(vocab.values()) + 1
        out = {}
        for piece, i in vocab.items():
            m = SPACE_MARKED_WORD.fullmatch(piece)
            if m:
                out[m.group(1)] = min(out.get(m.group(1), 1.0), i / size)
        return out


def byte_spans_to_char_spans(text: str, token_bytes: list[bytes]) -> list[tuple[int, int]]:
    """Turn consecutive token byte lengths into character spans of `text`.

    A token holding only part of a multi-byte character still overlaps that
    whole character.
    """
    char_of_byte = [i for i, ch in enumerate(text) for _ in ch.encode("utf-8")]
    spans, pos = [], 0
    for tb in token_bytes:
        if tb:
            spans.append((char_of_byte[pos], char_of_byte[pos + len(tb) - 1] + 1))
        else:
            at = char_of_byte[pos] if pos < len(char_of_byte) else len(text)
            spans.append((at, at))
        pos += len(tb)
    return spans


class TiktokenTokeniser(Tokeniser):
    """An OpenAI tiktoken encoding, read from tiktoken's local cache."""

    def __init__(self, id: str, encoding: str, cache_dir: Path):
        os.environ["TIKTOKEN_CACHE_DIR"] = str(cache_dir)
        import tiktoken

        self.id = id
        self._enc = tiktoken.get_encoding(encoding)

    def spans(self, text):
        tokens = self._enc.encode(text, disallowed_special=())
        return byte_spans_to_char_spans(
            text, [self._enc.decode_single_token_bytes(t) for t in tokens]
        )

    def whole_words(self):
        size = self._enc.n_vocab
        out = {}
        for i in range(size):
            try:
                b = self._enc.decode_single_token_bytes(i)
            except KeyError:  # gaps in the id range
                continue
            if b[:1] == b" " and WHOLE_WORD.fullmatch(b[1:].decode("ascii", "replace")):
                out.setdefault(b[1:].decode("ascii"), i / size)
        return out


def cost(tok: Tokeniser, text: str, start: int, end: int) -> int:
    """Number of tokens overlapping text[start:end]."""
    return sum(1 for s, e in tok.spans(text) if s < end and e > start and e > s)


# ---------------------------------------------------------------------------
# Config files


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_toml(path: Path) -> dict:
    if not path.exists():
        raise SetupError(f"{path} not found")
    with path.open("rb") as f:
        try:
            return tomllib.load(f)
        except tomllib.TOMLDecodeError as err:
            raise SetupError(f"{path}: {err}") from None


def load_panel(path: Path) -> list[dict]:
    entries = load_toml(path).get("tokeniser", [])
    seen = set()
    for e in entries:
        where = f"{path.name}: tokeniser {e.get('id', '?')}"
        if "id" not in e or "kind" not in e:
            raise SetupError(f"{where}: needs id and kind")
        if e["id"] in seen:
            raise SetupError(f"{where}: duplicate id")
        seen.add(e["id"])
        need = {"tiktoken": ["encoding"], "hf": ["repo", "file"]}.get(e["kind"])
        if need is None:
            raise SetupError(f"{where}: kind must be 'tiktoken' or 'hf'")
        missing = [k for k in need if k not in e]
        if missing:
            raise SetupError(f"{where}: missing {', '.join(missing)}")
    return entries


@dataclass
class Item:
    kind: str
    concept: str
    candidate: str
    alternatives: list[str] = field(default_factory=list)
    # Names of the contexts this item appears in; None means all of its kind.
    contexts: list[str] | None = None

    def words(self):
        return [self.candidate, *self.alternatives]


@dataclass
class Candidates:
    contexts: dict[str, dict[str, str]]
    items: list[Item]
    layout_sample: str = ""
    layout_styles: dict[str, str] = field(default_factory=dict)


def load_candidates(path: Path) -> Candidates:
    data = load_toml(path)
    contexts = data.get("contexts", {})
    items = []
    for kind in KINDS:
        ctx = contexts.get(kind)
        if not ctx:
            raise SetupError(f"{path.name}: no [contexts.{kind}] table")
        for name, template in ctx.items():
            if template.count(SLOT) != 1:
                raise SetupError(
                    f"{path.name}: contexts.{kind}.{name} must contain {SLOT} exactly once"
                )
        for entry in data.get(kind, []):
            if "candidate" not in entry:
                raise SetupError(f"{path.name}: a [[{kind}]] entry has no candidate")
            where = entry.get("contexts")
            if where is not None:
                unknown = [c for c in where if c not in ctx]
                if unknown or not where:
                    raise SetupError(
                        f"{path.name}: {kind} `{entry['candidate']}` lists unknown contexts "
                        f"{unknown or '(none)'}; known: {', '.join(ctx)}"
                    )
            items.append(
                Item(
                    kind,
                    entry.get("concept", entry["candidate"]),
                    entry["candidate"],
                    list(entry.get("alternatives", [])),
                    list(where) if where is not None else None,
                )
            )
    layout = data.get("layout", {})
    return Candidates(contexts, items, layout.get("sample", ""), layout.get("styles", {}))


def fill(template: str, word: str) -> tuple[str, int, int]:
    start = template.index(SLOT)
    return template.replace(SLOT, word, 1), start, start + len(word)


def reindent(sample: str, indent: str) -> str:
    """Replace each leading tab with `indent`; nothing else changes."""
    out = []
    for line in sample.split("\n"):
        stripped = line.lstrip("\t")
        out.append(indent * (len(line) - len(stripped)) + stripped)
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Fetching


def fetch(panel: list[dict], cache: Path, lock_path: Path, only: set[str] | None) -> int:
    """Download tokeniser files and update the lock. Returns how many failed."""
    lock = json.loads(lock_path.read_text("utf-8")) if lock_path.exists() else {}
    failed = 0
    for e in panel:
        if only and e["id"] not in only:
            continue
        try:
            lock[e["id"]] = (fetch_tiktoken if e["kind"] == "tiktoken" else fetch_hf)(e, cache)
            print(f"fetched {e['id']}", flush=True)
        except Exception as err:  # report and carry on with the rest
            failed += 1
            print(f"skipped {e['id']}: {explain_fetch_error(e, err)}", file=sys.stderr, flush=True)
    lock_path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", "utf-8", newline="\n")
    return failed


def tiktoken_dir(cache: Path, encoding: str) -> Path:
    # One folder per encoding, so every file in it belongs to that encoding.
    return cache / "tiktoken" / encoding


def fetch_tiktoken(e: dict, cache: Path) -> dict:
    tdir = tiktoken_dir(cache, e["encoding"])
    tdir.mkdir(parents=True, exist_ok=True)
    tok = TiktokenTokeniser(e["id"], e["encoding"], tdir)
    import tiktoken

    files = sorted(f.name for f in tdir.iterdir() if f.is_file() and not f.name.endswith(".tmp"))
    return {
        "kind": "tiktoken",
        "encoding": e["encoding"],
        "tiktoken_version": tiktoken.__version__,
        "n_vocab": tok._enc.n_vocab,
        "cache_files": {f: sha256_file(tdir / f) for f in files},
    }


def fetch_hf(e: dict, cache: Path) -> dict:
    from huggingface_hub import HfApi, hf_hub_download

    sha = HfApi().model_info(e["repo"], revision=e.get("revision", "main")).sha
    dest = cache / "hf" / e["id"]
    path = Path(
        hf_hub_download(e["repo"], e["file"], revision=sha, local_dir=str(dest))
    )
    return {
        "kind": "hf",
        "repo": e["repo"],
        "revision": sha,
        "file": path.resolve().relative_to(cache.resolve()).as_posix(),
        "sha256": sha256_file(path),
    }


def explain_fetch_error(e: dict, err: Exception) -> str:
    name = type(err).__name__
    if name == "ModuleNotFoundError":
        return f"{err}. Install the packages in requirements.txt."
    if name in ("GatedRepoError",) or "401" in str(err) or "403" in str(err):
        return (
            f"{e.get('repo')} is gated. Accept its licence on the Hugging Face "
            "page, log in with `hf auth login`, then fetch again."
        )
    if name in ("RepositoryNotFoundError", "RevisionNotFoundError", "EntryNotFoundError"):
        return f"{e.get('repo')} / {e.get('file')} not found ({name}). Check panel.toml."
    return f"{name}: {err}"


# ---------------------------------------------------------------------------
# Loading fetched tokenisers (offline)


def load_tokenisers(panel: list[dict], cache: Path, lock_path: Path, only: set[str] | None):
    """Load every fetched tokeniser. Returns (tokenisers, notes about skipped ones)."""
    if not lock_path.exists():
        raise SetupError(f"{lock_path.name} not found: run `fetch` first")
    lock = json.loads(lock_path.read_text("utf-8"))
    toks, notes = [], []
    for e in panel:
        if only and e["id"] not in only:
            continue
        entry = lock.get(e["id"])
        if entry is None:
            notes.append(f"{e['id']}: not fetched")
            continue
        try:
            toks.append(load_one(e, entry, cache))
        except SetupError as err:
            notes.append(f"{e['id']}: {err}")
    return toks, notes


def load_one(e: dict, entry: dict, cache: Path) -> Tokeniser:
    if entry["kind"] != e["kind"]:
        raise SetupError("lock entry doesn't match panel.toml: fetch again")
    if e["kind"] == "hf":
        if entry["repo"] != e["repo"]:
            raise SetupError("lock entry doesn't match panel.toml: fetch again")
        path = cache / entry["file"]
        if not path.exists():
            raise SetupError(f"{path} missing: fetch again")
        if sha256_file(path) != entry["sha256"]:
            raise SetupError(f"{path} doesn't match the hash in the lock file")
        return HFTokeniser(e["id"], path)
    tdir = tiktoken_dir(cache, entry["encoding"])
    for f, digest in entry["cache_files"].items():
        # Check before tiktoken sees the cache, so it never downloads silently.
        if not (tdir / f).exists():
            raise SetupError("tiktoken cache missing: fetch again")
        if sha256_file(tdir / f) != digest:
            raise SetupError(f"{tdir / f} doesn't match the hash in the lock file")
    if not entry["cache_files"]:
        raise SetupError("no tiktoken cache recorded: fetch again")
    try:
        return TiktokenTokeniser(e["id"], entry["encoding"], tdir)
    except ModuleNotFoundError:
        raise SetupError("tiktoken isn't installed") from None


# ---------------------------------------------------------------------------
# Scoring


@dataclass
class Score:
    item: Item
    word: str
    # costs[tokeniser id][context name] = tokens
    costs: dict[str, dict[str, int]]

    def worst(self, tid):
        return max(self.costs[tid].values())

    def worst_all(self):
        return max(self.worst(t) for t in self.costs)

    def total(self):
        return sum(sum(c.values()) for c in self.costs.values())


def score_items(cands: Candidates, toks: list[Tokeniser]) -> list[Score]:
    scores = []
    for item in cands.items:
        for word in item.words():
            costs = {}
            for tok in toks:
                costs[tok.id] = {}
                for ctx, template in cands.contexts[item.kind].items():
                    if item.contexts is not None and ctx not in item.contexts:
                        continue
                    text, s, e = fill(template, word)
                    costs[tok.id][ctx] = cost(tok, text, s, e)
            scores.append(Score(item, word, costs))
    return scores


def score_layout(cands: Candidates, toks: list[Tokeniser]) -> dict[str, dict[str, int]]:
    if not cands.layout_sample or not cands.layout_styles:
        return {}
    return {
        style: {tok.id: len(tok.spans(reindent(cands.layout_sample, indent))) for tok in toks}
        for style, indent in cands.layout_styles.items()
    }


def starts_lines(item: Item, cands: Candidates) -> bool:
    """Can this item begin an indented line? True if one of its contexts
    puts it straight after leading whitespace."""
    ctx = cands.contexts[item.kind]
    names = item.contexts if item.contexts is not None else list(ctx)
    return any(re.match(r"[ \t]+\{\}", ctx[n]) for n in names)


def line_start_splits(cands: Candidates, toks: list[Tokeniser]) -> dict[str, dict[str, list[str]]]:
    """For each indentation style, the line-starting candidates each tokeniser
    splits into more than one token when they follow that indentation."""
    words = sorted({i.candidate for i in cands.items if starts_lines(i, cands)})
    out = {}
    for style, indent in cands.layout_styles.items():
        out[style] = {}
        for tok in toks:
            out[style][tok.id] = [
                w for w in words if cost(tok, *fill(indent + SLOT + " x", w)) > 1
            ]
    return out


def problems(scores: list[Score]) -> list[str]:
    """Candidates that aren't a single token in every tokeniser and context."""
    out = []
    for sc in scores:
        if sc.word != sc.item.candidate:
            continue
        bad = [
            f"{tid} ({', '.join(c for c, n in ctx.items() if n > 1)})"
            for tid, ctx in sc.costs.items()
            if max(ctx.values()) > 1
        ]
        if bad:
            out.append(f"{sc.item.kind[:-1]} `{sc.word}`: more than one token in {'; '.join(bad)}")
    return out


def cheaper_alternatives(scores: list[Score]) -> list[str]:
    out, by_item = [], {}
    for sc in scores:
        by_item.setdefault(id(sc.item), []).append(sc)
    for group in by_item.values():
        cand = next(s for s in group if s.word == s.item.candidate)
        for alt in group:
            if alt is not cand and alt.total() < cand.total():
                out.append(
                    f"`{alt.word}` costs {alt.total()} tokens over the panel, "
                    f"`{cand.word}` costs {cand.total()} ({cand.item.concept})"
                )
    return out


def md_cell(text: str) -> str:
    return text.replace("|", "\\|")


def report(scores, layout, toks, notes, splits=None) -> str:
    ids = [t.id for t in toks]
    lines = [f"Tokenisers: {', '.join(ids)}"]
    lines += [f"Not measured: {n}" for n in notes]
    for kind in KINDS:
        rows = [s for s in scores if s.item.kind == kind]
        if not rows:
            continue
        lines += [
            "",
            f"## {kind.capitalize()}",
            "",
            "Worst case over contexts, in tokens. Alternatives are in brackets.",
            "",
            "|Concept|Word|" + "|".join(ids) + "|Worst|",
            "|-|-|" + "|".join("-" for _ in ids) + "|-|",
        ]
        for s in rows:
            word = f"`{md_cell(s.word)}`" if s.word == s.item.candidate else f"(`{md_cell(s.word)}`)"
            concept = s.item.concept if s.word == s.item.candidate else ""
            cells = "|".join(str(s.worst(t)) for t in ids)
            lines.append(f"|{md_cell(concept)}|{word}|{cells}|{s.worst_all()}|")
    if layout:
        lines += [
            "",
            "## Indentation",
            "",
            "Tokens for the whole sample program in each style.",
            "",
            "|Style|" + "|".join(ids) + "|",
            "|-|" + "|".join("-" for _ in ids) + "|",
        ]
        for style, per in layout.items():
            lines.append(f"|{style}|" + "|".join(str(per[t]) for t in ids) + "|")
    if splits:
        lines += [
            "",
            "How many line-starting candidates split into more than one token",
            "straight after each style of indentation:",
            "",
            "|Style|" + "|".join(ids) + "|",
            "|-|" + "|".join("-" for _ in ids) + "|",
        ]
        for style, per in splits.items():
            lines.append(f"|{style}|" + "|".join(str(len(per[t])) for t in ids) + "|")
        for style, per in splits.items():
            split_words = sorted({w for ws in per.values() for w in ws})
            if split_words:
                lines.append(f"\n{style} splits: " + ", ".join(f"`{w}`" for w in split_words))
    probs = problems(scores)
    lines += ["", "## Candidates that aren't a single token everywhere", ""]
    lines += [f"- {p}" for p in probs] or ["None."]
    alts = cheaper_alternatives(scores)
    if alts:
        lines += ["", "## Alternatives that cost fewer tokens than the candidate", ""]
        lines += [f"- {a}" for a in alts]
    return "\n".join(lines) + "\n"


def results_json(scores, layout, toks, notes, splits=None) -> dict:
    return {
        "tokenisers": [t.id for t in toks],
        "not_measured": notes,
        "items": [
            {
                "kind": s.item.kind,
                "concept": s.item.concept,
                "word": s.word,
                "candidate": s.word == s.item.candidate,
                "costs": s.costs,
            }
            for s in scores
        ],
        "layout": layout,
        "line_start_splits": splits or {},
        "problems": problems(scores),
    }


def run_score(cands, toks, notes, check, json_path):
    """Score and report. Returns the exit code."""
    if not toks:
        raise SetupError("no tokenisers loaded: " + ("; ".join(notes) or "panel is empty"))
    scores = score_items(cands, toks)
    layout = score_layout(cands, toks)
    splits = line_start_splits(cands, toks)
    sys.stdout.write(report(scores, layout, toks, notes, splits))
    if json_path:
        Path(json_path).write_text(
            json.dumps(results_json(scores, layout, toks, notes, splits), indent=2) + "\n",
            "utf-8",
            newline="\n",
        )
    return 1 if check and problems(scores) else 0


def show(text: str, toks: list[Tokeniser]) -> str:
    out = []
    for tok in toks:
        spans = tok.spans(text)
        pieces = " | ".join(repr(text[s:e])[1:-1] for s, e in spans)
        out.append(f"{tok.id:>10} {len(spans):>3}: {pieces}")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Command line


def source_costs(folder, toks):
    """Count files separately. Never combine their token boundaries."""
    files = sorted(p for p in folder.rglob("*.daj") if not p.name.endswith(".original.daj"))
    if not files:
        raise SetupError("no DAJ sources found")
    rows = {}
    for path in files:
        source = path.read_text(encoding="utf-8")
        rows[path.relative_to(folder).as_posix()] = {tok.id: len(tok.spans(source)) for tok in toks}
    return rows


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--panel", type=Path, default=DEFAULT_PANEL)
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    p.add_argument("--only", help="comma-separated tokeniser ids to use")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fetch", help="download tokeniser files and update the lock")
    sp = sub.add_parser("score", help="measure the candidates (offline)")
    sp.add_argument("--candidates", type=Path, default=DEFAULT_CANDIDATES)
    sp.add_argument("--json", help="also write full results to this file")
    sp.add_argument("--check", action="store_true", help="exit 1 if a candidate isn't one token everywhere")
    sh = sub.add_parser("show", help="show how each tokeniser splits some text (offline)")
    sh.add_argument("text")
    files = sub.add_parser("sources", help="count current DAJ source files offline")
    files.add_argument("folder", nargs="?", type=Path, default=HERE.parent / "core" / "examples")
    lx = sub.add_parser("lexicon", help="build lexicon.tsv of single-token words for names (offline)")
    lx.add_argument("--config", type=Path, default=HERE / "lexicon.toml")
    lx.add_argument("--candidates", type=Path, default=DEFAULT_CANDIDATES)
    lx.add_argument("--corpus", type=Path, help="folder of code to count words in (default: Python's standard library)")
    lx.add_argument("--out", type=Path, default=HERE / "lexicon.tsv")
    args = p.parse_args(argv)
    only = set(args.only.split(",")) if args.only else None

    try:
        panel = load_panel(args.panel)
        if args.cmd == "fetch":
            failed = fetch(panel, args.cache, args.lock, only)
            return 1 if failed else 0
        toks, notes = load_tokenisers(panel, args.cache, args.lock, only)
        if args.cmd == "sources":
            if not toks:
                raise SetupError("no tokenisers loaded: " + "; ".join(notes))
            print(json.dumps(dict(files=source_costs(args.folder, toks), skipped=notes), indent=2))
            return 0
        if args.cmd == "show":
            if not toks:
                raise SetupError("no tokenisers loaded: " + "; ".join(notes))
            text = args.text.replace("\\t", "\t").replace("\\n", "\n")
            sys.stdout.write(show(text, toks))
            return 0
        if args.cmd == "lexicon":
            # lexicon.py imports this module; make sure it gets this copy
            # rather than loading a second one when we run as __main__.
            sys.modules.setdefault("tokcost", sys.modules[__name__])
            import lexicon

            return lexicon.run(args, panel, toks, notes)
        return run_score(load_candidates(args.candidates), toks, notes, args.check, args.json)
    except SetupError as err:
        print(f"tokcost: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

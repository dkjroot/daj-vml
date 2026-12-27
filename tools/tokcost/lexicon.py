"""Build a lexicon of words that are a single token in every tokeniser on the
panel, for naming things in DAJ programs.

The words come from the tokenisers' own vocabularies: every lowercase word
that all of them hold as one space-prefixed token. That set contains plenty
of fragments (`th`, `con`, `wh`), so a word must also turn up as an identifier
often enough in a reference corpus: by default the Python standard library
source that ships with the interpreter (tokenised so prose in docstrings and
comments is ignored) plus the repository's `.daj` examples.

Each surviving word is then measured in the positions identifiers take, and
gets a tier:

  everywhere  one token after a space, `(`, `.` and `[`
  spaced      one token only after a space (after `=`, an operator, `, `)

plus a flag saying whether its capitalised form is one token as a type name.
Words DAJ reserves (keywords, core library names, constructors, literals) are
left out, because shadowing is banned and they can't be used as names anyway.
"""
from __future__ import annotations

import collections
import hashlib
import io
import re
import sys
import sysconfig
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

import tokcost as t

DEFAULT_CONFIG = t.HERE / "lexicon.toml"
DEFAULT_OUT = t.HERE / "lexicon.tsv"
DAJ_EXAMPLES = t.HERE.parent / "core" / "examples"
TIERS = ("everywhere", "spaced")
SKIP_DIRS = {"site-packages", "test", "tests", "__pycache__", "idlelib", "turtledemo"}
CORPUS_WORD = re.compile(r"(?<![A-Za-z0-9_])[a-z]{2,}(?![A-Za-z0-9_])")
DAJ_COMMENT_OR_STR = re.compile(r'#[^\n]*|"(?:\\.|[^"\\])*"')


@dataclass
class Config:
    spaced: dict[str, str]
    tight: dict[str, str]
    type_names: dict[str, str]
    min_count: int = 20
    min_length: int = 3
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    reserved: list[str] = field(default_factory=list)
    corpus_extensions: list[str] = field(default_factory=lambda: [".py", ".daj"])


def load_config(path: Path) -> Config:
    data = t.load_toml(path)
    ctx = data.get("contexts", {})
    for group in ("spaced", "tight", "type_names"):
        if not ctx.get(group):
            raise t.SetupError(f"{path.name}: no [contexts.{group}] table")
        for name, template in ctx[group].items():
            if template.count(t.SLOT) != 1:
                raise t.SetupError(
                    f"{path.name}: contexts.{group}.{name} must contain {t.SLOT} exactly once"
                )
    filt = data.get("filter", {})
    return Config(
        spaced=ctx["spaced"],
        tight=ctx["tight"],
        type_names=ctx["type_names"],
        min_count=int(filt.get("min_count", 20)),
        min_length=int(filt.get("min_length", 3)),
        allow=list(filt.get("allow", [])),
        deny=list(filt.get("deny", [])),
        reserved=list(data.get("reserved", {}).get("extra", [])),
        corpus_extensions=list(data.get("corpus", {}).get("extensions", [".py", ".daj"])),
    )


def default_corpus() -> Path:
    return Path(sysconfig.get_paths()["stdlib"])


def python_identifiers(text: str) -> list[str]:
    """Extract lowercase whole-word identifiers from Python code, ignoring
    docstrings, string literals and comments."""
    words = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.NAME and CORPUS_WORD.fullmatch(tok.string):
                words.append(tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return words


def daj_identifiers(text: str) -> list[str]:
    cleaned = DAJ_COMMENT_OR_STR.sub(" ", text)
    return CORPUS_WORD.findall(cleaned)


def count_words(root: Path, extensions: list[str]) -> collections.Counter:
    """Whole lowercase code identifiers in every file under `root` with one of
    the extensions, skipping test and third-party folders."""
    if not root.is_dir():
        raise t.SetupError(f"corpus folder {root} not found")
    counts = collections.Counter()
    for path in sorted(root.rglob("*")):
        if path.suffix not in extensions or not path.is_file():
            continue
        if path.name.endswith(".original.daj"):
            continue
        if SKIP_DIRS & set(path.relative_to(root).parts):
            continue
        text = path.read_text("utf-8", "ignore")
        if path.suffix == ".py":
            counts.update(python_identifiers(text))
        elif path.suffix == ".daj":
            counts.update(daj_identifiers(text))
        else:
            counts.update(CORPUS_WORD.findall(text))
    return counts


def reserved_words(cands: t.Candidates, cfg: Config) -> set[str]:
    words = {i.candidate for i in cands.items if i.kind in ("names", "keywords")}
    return words | set(cfg.reserved)


def single_everywhere(toks, contexts: dict[str, str], word: str) -> bool:
    return all(
        t.cost(tok, *t.fill(template, word)) == 1
        for tok in toks
        for template in contexts.values()
    )


@dataclass
class Entry:
    word: str
    tier: str
    type_ok: bool
    rank: float  # mean position in the vocabularies, 0 = first
    count: int


def build(toks, vocabs, counts, cfg: Config, reserved: set[str]) -> list[Entry]:
    """The lexicon, most useful words first: tier, then rank."""
    if not toks:
        return []
    shared = set.intersection(*(set(v) for v in vocabs))
    deny, allow = set(cfg.deny), set(cfg.allow)
    entries = []
    for word in shared:
        if word in reserved or word in deny:
            continue
        if word not in allow and (len(word) < cfg.min_length or counts[word] < cfg.min_count):
            continue
        if not single_everywhere(toks, cfg.spaced, word):
            continue
        tier = "everywhere" if single_everywhere(toks, cfg.tight, word) else "spaced"
        entries.append(
            Entry(
                word,
                tier,
                single_everywhere(toks, cfg.type_names, word.capitalize()),
                sum(v[word] for v in vocabs) / len(vocabs),
                counts[word],
            )
        )
    entries.sort(key=lambda e: (TIERS.index(e.tier), e.rank, e.word))
    return entries


def to_tsv(entries: list[Entry], header: list[str]) -> str:
    lines = [f"# {h}" if h else "#" for h in header]
    lines.append("word\ttier\ttype_name\tvocab_rank\tcorpus_count")
    for e in entries:
        lines.append(
            f"{e.word}\t{e.tier}\t{'yes' if e.type_ok else 'no'}\t{e.rank:.4f}\t{e.count}"
        )
    return "\n".join(lines) + "\n"


def summary(entries: list[Entry], sample: int = 40) -> str:
    out = []
    for tier in TIERS:
        words = [e.word for e in entries if e.tier == tier]
        out.append(f"{tier}: {len(words)} words")
        if words:
            out.append("  " + " ".join(words[:sample]) + (" ..." if len(words) > sample else ""))
    types = sum(e.type_ok for e in entries)
    out.append(f"capitalised form is one token as a type name: {types} of {len(entries)}")
    return "\n".join(out) + "\n"


def run(args, panel, toks, notes) -> int:
    if not toks:
        raise t.SetupError("no tokenisers loaded: " + "; ".join(notes))
    cfg = load_config(args.config)
    cands = t.load_candidates(args.candidates)
    corpus = args.corpus or default_corpus()
    counts = count_words(corpus, cfg.corpus_extensions)
    if args.corpus is None and DAJ_EXAMPLES.is_dir() and ".daj" in cfg.corpus_extensions:
        counts.update(count_words(DAJ_EXAMPLES, [".daj"]))
        corpus_name = (
            f"Python {sys.version_info.major}.{sys.version_info.minor} standard library "
            "code identifiers + tools/core/examples/*.daj"
        )
    else:
        corpus_name = (
            f"Python {sys.version_info.major}.{sys.version_info.minor} standard library"
            if args.corpus is None
            else f"{corpus.name}/"
        )
    print(f"reading vocabularies of {', '.join(tok.id for tok in toks)}", file=sys.stderr, flush=True)
    vocabs = [tok.whole_words() for tok in toks]
    entries = build(toks, vocabs, counts, cfg, reserved_words(cands, cfg))
    lock_hash = hashlib.sha256(args.lock.read_bytes()).hexdigest()[:12]
    header = [
        "DAJ naming lexicon: words that are one token in every tokeniser listed.",
        "Generated by tools/tokcost/tokcost.py lexicon; edit lexicon.toml, not this file.",
        "",
        f"tokenisers: {', '.join(tok.id for tok in toks)} (panel.lock.json {lock_hash})",
        *(f"not included: {n}" for n in notes),
        f"word filter: {corpus_name}, seen at least {cfg.min_count} times, "
        f"{cfg.min_length}+ letters unless allowed",
        "tier everywhere: one token after a space, '(', '.' and '['",
        "tier spaced: one token after a space only",
        "type_name: the capitalised form is one token where a type name goes",
        "vocab_rank: mean position in the vocabularies (lower is usually more common)",
    ]
    Path(args.out).write_text(to_tsv(entries, header), "utf-8", newline="\n")
    sys.stdout.write(summary(entries))
    print(f"written to {args.out}")
    return 0

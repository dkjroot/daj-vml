"""Tests for tokcost.py and lexicon.py. They use fake tokenisers, so no
downloads needed."""
import collections
import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

import tokcost
import lexicon

HERE = Path(__file__).resolve().parent


class FakeTokeniser(tokcost.Tokeniser):
    """Whitespace sticks to the next chunk; words split every `chunk`
    characters; each operator in `ops` is one token, other punctuation is
    one token per character."""

    def __init__(self, id="fake", chunk=3, ops=()):
        self.id = id
        alts = "".join(re.escape(o) + "|" for o in ops)
        self._re = re.compile(r"\s*(?:\w{1,%d}|%s[^\w\s])" % (chunk, alts))

    def spans(self, text):
        return [m.span() for m in self._re.finditer(text)]


class Sources(unittest.TestCase):
    def test_current_files_counted_individually(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "sub").mkdir()
            (root / "sub" / "test.daj").write_bytes(b"fn abc")
            (root / "test.original.daj").write_bytes(b"old")
            (root / "test.spec.daj").write_bytes(b"fn")
            self.assertEqual(tokcost.source_costs(root, [FakeTokeniser()]),
                             {"sub/test.daj": {"fake": 2}, "test.spec.daj": {"fake": 1}})


def candidates(**overrides):
    contexts = {
        "names": {"call": "  n := {}(xs)", "import": "use std: a, {}"},
        "keywords": {"line": "  {} x"},
        "operators": {"spaced": "  x {} y"},
    }
    items = [
        tokcost.Item("names", "number of elements", "len", ["length"]),
        tokcost.Item("keywords", "ret", "ret", ["return"]),
        tokcost.Item("operators", "binding", ":="),
    ]
    c = tokcost.Candidates(contexts, items, "a\n\tb\n\t\tc", {"tab": "\t", "four": "    "})
    for k, v in overrides.items():
        setattr(c, k, v)
    return c


class CostTests(unittest.TestCase):
    def test_single_token_word(self):
        tok = FakeTokeniser()
        text, s, e = tokcost.fill("  n := {}(xs)", "len")
        self.assertEqual(tokcost.cost(tok, text, s, e), 1)

    def test_word_split_across_tokens(self):
        tok = FakeTokeniser()
        text, s, e = tokcost.fill("  n := {}(xs)", "length")
        self.assertEqual(tokcost.cost(tok, text, s, e), 2)

    def test_token_swallowing_neighbour_counts_once(self):
        # " len" includes the space before the name; still one token.
        tok = FakeTokeniser()
        text, s, e = tokcost.fill("a {}", "len")
        self.assertEqual(text, "a len")
        self.assertEqual(tokcost.cost(tok, text, s, e), 1)

    def test_operator_split_into_characters(self):
        tok = FakeTokeniser()
        text, s, e = tokcost.fill("  x {} y", ":=")
        self.assertEqual(tokcost.cost(tok, text, s, e), 2)

    def test_zero_length_tokens_ignored(self):
        class Zero(tokcost.Tokeniser):
            id = "zero"

            def spans(self, text):
                return [(0, 0), (0, len(text))]

        self.assertEqual(tokcost.cost(Zero(), "len", 0, 3), 1)


class ByteSpanTests(unittest.TestCase):
    def test_ascii(self):
        self.assertEqual(
            tokcost.byte_spans_to_char_spans("ab cd", [b"ab", b" cd"]),
            [(0, 2), (2, 5)],
        )

    def test_multibyte_character_split_between_tokens(self):
        text = "a≤b"  # "≤" is three bytes in UTF-8
        enc = "≤".encode()
        spans = tokcost.byte_spans_to_char_spans(text, [b"a", enc[:2], enc[2:] + b"b"])
        self.assertEqual(spans, [(0, 1), (1, 2), (1, 3)])
        # Both tokens touching "≤" count towards its cost.
        class Fixed(tokcost.Tokeniser):
            id = "fixed"

            def spans(self, t):
                return spans

        self.assertEqual(tokcost.cost(Fixed(), text, 1, 2), 2)


class ConfigTests(unittest.TestCase):
    def test_repo_candidates_load(self):
        c = tokcost.load_candidates(HERE / "candidates.toml")
        kinds = {i.kind for i in c.items}
        self.assertEqual(kinds, set(tokcost.KINDS))
        self.assertIn("\t", c.layout_sample)
        self.assertEqual(set(c.layout_styles), {"tab", "two_spaces", "four_spaces"})
        words = [w for i in c.items for w in i.words()]
        self.assertEqual(len(words), len(set(words)), "a word is listed twice")

    def test_repo_panel_loads(self):
        panel = tokcost.load_panel(HERE / "panel.toml")
        self.assertGreaterEqual(len(panel), 5)

    def write(self, text):
        d = tempfile.mkdtemp()
        p = Path(d) / "f.toml"
        p.write_text(text, "utf-8")
        return p

    def test_context_needs_exactly_one_slot(self):
        p = self.write(
            '[contexts.names]\nbad = "{} {}"\n[contexts.keywords]\na = "{}"\n'
            '[contexts.operators]\na = "{}"\n'
        )
        with self.assertRaisesRegex(tokcost.SetupError, "exactly once"):
            tokcost.load_candidates(p)

    def test_entry_contexts_must_exist(self):
        p = self.write(
            '[contexts.names]\na = "{}"\n[contexts.keywords]\nline = "{}"\n'
            '[contexts.operators]\na = "{}"\n'
            '[[keywords]]\ncandidate = "ret"\ncontexts = ["line", "nowhere"]\n'
        )
        with self.assertRaisesRegex(tokcost.SetupError, "unknown contexts.*nowhere"):
            tokcost.load_candidates(p)

    def test_entry_contexts_cannot_be_empty(self):
        p = self.write(
            '[contexts.names]\na = "{}"\n[contexts.keywords]\nline = "{}"\n'
            '[contexts.operators]\na = "{}"\n'
            '[[keywords]]\ncandidate = "ret"\ncontexts = []\n'
        )
        with self.assertRaisesRegex(tokcost.SetupError, "unknown contexts"):
            tokcost.load_candidates(p)

    def test_repo_keywords_all_say_where_they_appear(self):
        c = tokcost.load_candidates(HERE / "candidates.toml")
        missing = [i.candidate for i in c.items if i.kind == "keywords" and not i.contexts]
        self.assertEqual(missing, [])

    def test_panel_rejects_unknown_kind(self):
        p = self.write('[[tokeniser]]\nid = "x"\nkind = "sentencepiece"\n')
        with self.assertRaisesRegex(tokcost.SetupError, "kind must be"):
            tokcost.load_panel(p)

    def test_panel_rejects_missing_fields(self):
        p = self.write('[[tokeniser]]\nid = "x"\nkind = "hf"\nrepo = "a/b"\n')
        with self.assertRaisesRegex(tokcost.SetupError, "missing file"):
            tokcost.load_panel(p)

    def test_panel_rejects_duplicate_ids(self):
        p = self.write(
            '[[tokeniser]]\nid = "x"\nkind = "tiktoken"\nencoding = "a"\n'
            '[[tokeniser]]\nid = "x"\nkind = "tiktoken"\nencoding = "b"\n'
        )
        with self.assertRaisesRegex(tokcost.SetupError, "duplicate"):
            tokcost.load_panel(p)

    def test_reindent_only_touches_leading_tabs(self):
        self.assertEqual(tokcost.reindent("a\n\tb\tc\n\t\td", "  "), "a\n  b\tc\n    d")


class LockTests(unittest.TestCase):
    def setUp(self):
        self.cache = Path(tempfile.mkdtemp())
        (self.cache / "hf" / "x").mkdir(parents=True)
        self.file = self.cache / "hf" / "x" / "tokenizer.json"
        self.file.write_text("{}", "utf-8")
        self.panel = [{"id": "x", "kind": "hf", "repo": "a/b", "file": "tokenizer.json"}]
        self.lock = self.cache / "lock.json"

    def write_lock(self, **entry):
        base = {"kind": "hf", "repo": "a/b", "revision": "abc", "file": "hf/x/tokenizer.json",
                "sha256": tokcost.sha256_file(self.file)}
        base.update(entry)
        self.lock.write_text(json.dumps({"x": base}), "utf-8")

    def test_no_lock_means_fetch_first(self):
        with self.assertRaisesRegex(tokcost.SetupError, "fetch"):
            tokcost.load_tokenisers(self.panel, self.cache, self.lock, None)

    def test_hash_mismatch_is_reported(self):
        self.write_lock(sha256="0" * 64)
        toks, notes = tokcost.load_tokenisers(self.panel, self.cache, self.lock, None)
        self.assertEqual(toks, [])
        self.assertIn("doesn't match the hash", notes[0])

    def test_repo_changed_in_panel(self):
        self.write_lock(repo="c/d")
        toks, notes = tokcost.load_tokenisers(self.panel, self.cache, self.lock, None)
        self.assertIn("fetch again", notes[0])

    def test_unfetched_entry_is_noted(self):
        self.lock.write_text("{}", "utf-8")
        toks, notes = tokcost.load_tokenisers(self.panel, self.cache, self.lock, None)
        self.assertEqual(notes, ["x: not fetched"])

    def test_missing_tiktoken_cache_never_downloads(self):
        panel = [{"id": "t", "kind": "tiktoken", "encoding": "cl100k_base"}]
        self.lock.write_text(json.dumps({"t": {"kind": "tiktoken", "encoding": "cl100k_base",
                                              "cache_files": {"abc": "0" * 64}}}), "utf-8")
        toks, notes = tokcost.load_tokenisers(panel, self.cache, self.lock, None)
        self.assertEqual(toks, [])
        self.assertIn("cache missing", notes[0])


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.toks = [FakeTokeniser("three", 3), FakeTokeniser("six", 6)]
        self.scores = tokcost.score_items(candidates(), self.toks)

    def by_word(self, word):
        return next(s for s in self.scores if s.word == word)

    def test_worst_case_over_contexts_and_tokenisers(self):
        length = self.by_word("length")
        self.assertEqual(length.worst("three"), 2)
        self.assertEqual(length.worst("six"), 1)
        self.assertEqual(length.worst_all(), 2)

    def test_problems_list_only_candidates(self):
        probs = tokcost.problems(self.scores)
        # "length" and "return" are alternatives, so only ":=" is a problem.
        self.assertEqual(len(probs), 1)
        self.assertIn("`:=`", probs[0])
        self.assertIn("three (spaced)", probs[0])

    def test_cheaper_alternative_is_flagged(self):
        c = candidates(items=[tokcost.Item("names", "count", "length", ["len"])])
        scores = tokcost.score_items(c, self.toks)
        alts = tokcost.cheaper_alternatives(scores)
        self.assertEqual(len(alts), 1)
        self.assertIn("`len`", alts[0])

    def test_item_contexts_limit_where_it_is_measured(self):
        c = candidates(items=[tokcost.Item("names", "count", "length", contexts=["import"])])
        (score,) = tokcost.score_items(c, self.toks)
        self.assertEqual(set(score.costs["three"]), {"import"})

    def test_tab_that_swallows_word_start_is_reported(self):
        class TabGlue(FakeTokeniser):
            def __init__(self):
                super().__init__("glue")
                self._re = re.compile(r"\t\w{0,2}|\s*(?:\w{1,3}|[^\w\s])")

        splits = tokcost.line_start_splits(candidates(), [TabGlue()])
        # Only the keyword "ret" can start a line in the test candidates.
        self.assertEqual(splits["tab"]["glue"], ["ret"])
        self.assertEqual(splits["four"]["glue"], [])
        text = tokcost.report([], {}, [TabGlue()], [], splits)
        self.assertIn("tab splits: `ret`", text)

    def test_starts_lines_follows_item_contexts(self):
        c = candidates()
        c.contexts["keywords"]["top"] = "{} x"
        self.assertTrue(tokcost.starts_lines(tokcost.Item("keywords", "r", "ret"), c))
        self.assertFalse(
            tokcost.starts_lines(tokcost.Item("keywords", "s", "spec", contexts=["top"]), c)
        )

    def test_layout_counts_whole_sample(self):
        layout = tokcost.score_layout(candidates(), self.toks)
        self.assertEqual(set(layout), {"tab", "four"})
        self.assertEqual(layout["tab"]["three"], 3)

    def test_report_escapes_pipes_in_tables(self):
        c = candidates(items=[tokcost.Item("operators", "or", "||")])
        text = tokcost.report(tokcost.score_items(c, self.toks), {}, self.toks, [])
        self.assertIn("`\\|\\|`", text)

    def run_score(self, check):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = tokcost.run_score(candidates(), self.toks, [], check, None)
        return code, out.getvalue()

    def test_check_fails_when_a_candidate_is_multi_token(self):
        code, out = self.run_score(check=True)
        self.assertEqual(code, 1)
        self.assertIn("## Names", out)

    def test_without_check_exit_is_zero(self):
        self.assertEqual(self.run_score(check=False)[0], 0)

    def test_check_passes_when_everything_is_one_token(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = tokcost.run_score(
                candidates(), [FakeTokeniser("big", 10, ops=[":="])], [], True, None
            )
        self.assertEqual(code, 0, out.getvalue())

    def test_json_output(self):
        path = Path(tempfile.mkdtemp()) / "r.json"
        with contextlib.redirect_stdout(io.StringIO()):
            tokcost.run_score(candidates(), self.toks, ["x: not fetched"], False, path)
        data = json.loads(path.read_text("utf-8"))
        self.assertEqual(data["tokenisers"], ["three", "six"])
        self.assertEqual(data["not_measured"], ["x: not fetched"])
        self.assertEqual(len(data["items"]), 5)

    def test_no_tokenisers_is_a_setup_error(self):
        with self.assertRaisesRegex(tokcost.SetupError, "not fetched"):
            tokcost.run_score(candidates(), [], ["x: not fetched"], False, None)


try:
    import tokenizers
except ModuleNotFoundError:
    tokenizers = None


@unittest.skipIf(tokenizers is None, "tokenizers package not installed")
class RealTokenizerFileTests(unittest.TestCase):
    """Train a tiny byte-level BPE locally and load it the way `score` does."""

    @classmethod
    def setUpClass(cls):
        from tokenizers import Tokenizer, decoders, models, pre_tokenizers, trainers

        tok = Tokenizer(models.BPE())
        tok.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok.decoder = decoders.ByteLevel()
        trainer = trainers.BpeTrainer(
            vocab_size=300, initial_alphabet=pre_tokenizers.ByteLevel.alphabet()
        )
        tok.train_from_iterator([" len(xs) n := len(xs)"] * 50, trainer)
        cls.dir = Path(tempfile.mkdtemp())
        cls.path = cls.dir / "tokenizer.json"
        tok.save(str(cls.path))

    def test_learned_word_is_one_token_unknown_word_is_more(self):
        tok = tokcost.HFTokeniser("tiny", self.path)
        text, s, e = tokcost.fill("  n := {}(xs)", "len")
        self.assertEqual(tokcost.cost(tok, text, s, e), 1)
        text, s, e = tokcost.fill("  n := {}(xs)", "lngth")
        self.assertGreater(tokcost.cost(tok, text, s, e), 1)

    def test_spans_cover_the_text(self):
        tok = tokcost.HFTokeniser("tiny", self.path)
        text = "  n := len(xs)"
        spans = tok.spans(text)
        self.assertEqual("".join(text[s:e] for s, e in spans), text)

    def test_loaded_through_lock(self):
        cache = self.dir
        lock = cache / "lock.json"
        lock.write_text(json.dumps({"tiny": {
            "kind": "hf", "repo": "a/b", "revision": "abc", "file": "tokenizer.json",
            "sha256": tokcost.sha256_file(self.path)}}), "utf-8")
        panel = [{"id": "tiny", "kind": "hf", "repo": "a/b", "file": "tokenizer.json"}]
        toks, notes = tokcost.load_tokenisers(panel, cache, lock, None)
        self.assertEqual(notes, [])
        self.assertEqual([t.id for t in toks], ["tiny"])

    def test_whole_words_finds_space_prefixed_words(self):
        tok = tokcost.HFTokeniser("tiny", self.path)
        words = tok.whole_words()
        self.assertIn("len", words)
        self.assertTrue(all(0 <= r < 1 for r in words.values()))
        self.assertTrue(all(re.fullmatch(r"[a-z]{2,}", w) for w in words))


class SpaceOnlyTokeniser(tokcost.Tokeniser):
    """Keeps a word whole only after a space; without one, splits it every 2
    letters. Mimics real tokenisers, which mostly hold ' word' as one token
    but not 'word'."""

    def __init__(self, id="spaceonly"):
        self.id = id
        # Runs of spaces leave the last one for the word, like real tokenisers.
        self._re = re.compile(r" [A-Za-z]{1,12}|[A-Za-z]{1,2}|\s+?(?=\s)|\s+|[^\w\s]|\w")

    def spans(self, text):
        return [m.span() for m in self._re.finditer(text)]


def lexicon_config(**kw):
    cfg = lexicon.Config(
        spaced={"binding": "  {} := f(x)"},
        tight={"argument": "f({})"},
        type_names={"annotation": "  x: {} := y", "element": "xs: []{}"},
        min_count=2,
        min_length=3,
    )
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class LexiconTests(unittest.TestCase):
    def setUp(self):
        self.toks = [SpaceOnlyTokeniser("a"), SpaceOnlyTokeniser("b")]
        self.vocabs = [
            {"total": 0.1, "id": 0.05, "order": 0.2, "zzz": 0.3, "only": 0.01},
            {"total": 0.3, "id": 0.05, "order": 0.1, "zzz": 0.3},
        ]
        self.counts = collections.Counter(total=5, id=1, order=5, zzz=1, only=9)

    def build(self, **kw):
        return lexicon.build(self.toks, self.vocabs, self.counts, lexicon_config(**kw), set())

    def test_word_must_be_in_every_vocabulary(self):
        self.assertNotIn("only", [e.word for e in self.build()])

    def test_filters_short_and_rare_words_unless_allowed(self):
        words = [e.word for e in self.build()]
        self.assertEqual(words, ["order", "total"])  # "id" short, "zzz" rare
        words = [e.word for e in self.build(allow=["id", "zzz"])]
        self.assertIn("id", words)
        self.assertIn("zzz", words)

    def test_reserved_and_denied_words_are_left_out(self):
        cfg = lexicon_config()
        words = [e.word for e in lexicon.build(self.toks, self.vocabs, self.counts, cfg, {"order"})]
        self.assertEqual(words, ["total"])
        self.assertEqual([e.word for e in self.build(deny=["total"])], ["order"])

    def test_tiers_and_type_names(self):
        entries = {e.word: e for e in self.build(allow=["id"])}
        # "id" is two letters, so it's one token even without a space.
        self.assertEqual(entries["id"].tier, "everywhere")
        self.assertEqual(entries["total"].tier, "spaced")
        # "Total" is whole after ": " but split after "[]".
        self.assertFalse(entries["total"].type_ok)
        self.assertTrue(entries["id"].type_ok)

    def test_order_is_tier_then_vocabulary_rank(self):
        entries = self.build(allow=["id"])
        self.assertEqual([e.word for e in entries], ["id", "order", "total"])
        self.assertAlmostEqual(entries[1].rank, 0.15)

    def test_word_must_be_one_token_after_a_space(self):
        class Splitter(SpaceOnlyTokeniser):
            def __init__(self):
                super().__init__("split")
                self._re = re.compile(r" ?[a-z]{1,4}|\s+|[^\w\s]|\w")

        entries = lexicon.build([Splitter()], [{"order": 0.1, "total": 0.2}],
                                self.counts, lexicon_config(), set())
        self.assertEqual([e.word for e in entries], [])  # " orde" + "r", " tota" + "l"

    def test_tsv_format(self):
        text = lexicon.to_tsv(self.build(), ["first line", "", "last"])
        lines = text.splitlines()
        self.assertEqual(lines[:3], ["# first line", "#", "# last"])
        self.assertEqual(lines[3].split("\t"), ["word", "tier", "type_name", "vocab_rank", "corpus_count"])
        self.assertEqual(lines[4].split("\t")[:3], ["order", "spaced", "no"])

    def test_count_words_counts_whole_words_and_skips_tests(self):
        root = Path(tempfile.mkdtemp())
        (root / "pkg").mkdir()
        (root / "tests").mkdir()
        (root / "pkg" / "a.py").write_text(
            '"""the docstring prose should not count"""\n# comment total\ntotal = order.total\ntotal_price = 1\nTotal\n',
            "utf-8",
        )
        (root / "pkg" / "b.daj").write_text("# order comment\nfn f(order: u32) -> r: u32\n", "utf-8")
        (root / "tests" / "b.py").write_text("total total total\n", "utf-8")
        (root / "pkg" / "c.txt").write_text("total\n", "utf-8")
        counts = lexicon.count_words(root, [".py", ".daj"])
        self.assertEqual(counts["total"], 2)  # not in comment, total_price, Total, tests/ or .txt
        self.assertEqual(counts["order"], 2)  # one from a.py, one from b.daj
        self.assertEqual(counts["the"], 0)

    def test_missing_corpus_is_a_setup_error(self):
        with self.assertRaisesRegex(tokcost.SetupError, "not found"):
            lexicon.count_words(Path(tempfile.mkdtemp()) / "nope", [".py"])

    def test_reserved_words_cover_keywords_names_and_extras(self):
        cfg = lexicon.load_config(lexicon.DEFAULT_CONFIG)
        reserved = lexicon.reserved_words(tokcost.load_candidates(HERE / "candidates.toml"), cfg)
        for word in ("fn", "let", "mut", "match", "return", "continue", "len", "opaque", "ok", "err", "none", "true"):
            self.assertIn(word, reserved)
        self.assertNotIn("var", reserved)  # an archived alternative, denied separately

    def test_repo_config_loads_and_lists_dont_overlap(self):
        cfg = lexicon.load_config(lexicon.DEFAULT_CONFIG)
        self.assertEqual(set(cfg.allow) & set(cfg.deny), set())
        self.assertEqual(len(cfg.deny), len(set(cfg.deny)), "a word is denied twice")

    def test_config_context_needs_one_slot(self):
        p = Path(tempfile.mkdtemp()) / "l.toml"
        p.write_text('[contexts.spaced]\na = "x"\n[contexts.tight]\na = "{}"\n'
                     '[contexts.type_names]\na = "{}"\n', "utf-8")
        with self.assertRaisesRegex(tokcost.SetupError, "exactly once"):
            lexicon.load_config(p)


@unittest.skipUnless(lexicon.DEFAULT_OUT.exists(), "lexicon.tsv not generated yet")
class CommittedLexiconTests(unittest.TestCase):
    """The committed lexicon.tsv agrees with the config it was built from."""

    @classmethod
    def setUpClass(cls):
        lines = lexicon.DEFAULT_OUT.read_text("utf-8").splitlines()
        cls.header = [l for l in lines if l.startswith("#")]
        body = [l.split("\t") for l in lines if not l.startswith("#")]
        cls.columns, cls.rows = body[0], body[1:]

    def test_shape(self):
        self.assertEqual(self.columns, ["word", "tier", "type_name", "vocab_rank", "corpus_count"])
        self.assertTrue(any("panel.lock.json" in h for h in self.header))
        self.assertGreater(len(self.rows), 500)
        for row in self.rows:
            self.assertEqual(len(row), 5, row)
            self.assertIn(row[1], lexicon.TIERS)
            self.assertIn(row[2], ("yes", "no"))
            self.assertRegex(row[0], r"^[a-z]{2,}$")

    def test_no_reserved_or_denied_words(self):
        cfg = lexicon.load_config(lexicon.DEFAULT_CONFIG)
        banned = set(cfg.deny) | lexicon.reserved_words(
            tokcost.load_candidates(HERE / "candidates.toml"), cfg)
        words = {r[0] for r in self.rows}
        self.assertEqual(sorted(banned & words), [])
        for v0_reserved in ("ok", "err", "match", "continue", "let", "mut", "return", "refine", "persist"):
            self.assertNotIn(v0_reserved, words)
        for prose_stopword in ("the", "that", "are", "have", "been"):
            self.assertNotIn(prose_stopword, words)

    def test_everywhere_tier_comes_first(self):
        tiers = [r[1] for r in self.rows]
        self.assertEqual(tiers, sorted(tiers, key=lexicon.TIERS.index))


class CliTests(unittest.TestCase):
    def test_score_without_lock_exits_2(self):
        d = Path(tempfile.mkdtemp())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = tokcost.main(["--lock", str(d / "none.json"), "--cache", str(d), "score"])
        self.assertEqual(code, 2)
        self.assertIn("run `fetch` first", err.getvalue())


if __name__ == "__main__":
    unittest.main()
